"""Existing Discovery daily archive: verified price continuity and research feedback.

Raw provider series and verified close packets remain separate. A price-only
bridge never represents a provider's complete volume/amount history or trading
permission. No new workflow, state file or opportunity producer.
"""
from __future__ import annotations

import hashlib
import copy
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BEIJING = timezone(timedelta(hours=8))
ARCHIVE = Path("data/market/discovery_history")
MIN_FULL = 65
MAX_HISTORY = 90


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


def equal_price(a, b):
    a, b = number(a), number(b)
    return a is not None and b is not None and a > 0 and b > 0 and math.isclose(a, b, rel_tol=0, abs_tol=1e-6)


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# Physical day-archive format only. The logical research trace and its
# canonical digest remain unchanged for historical and learning consumers.
TRACE_STORAGE_FORMAT = "SHA256_OBSERVATION_POOL_V1"
TRACE_SINGLE_OBSERVATIONS = ("first", "latest", "first_validated", "first_candidate",
                             "first_eligible", "first_formal_handoff")
TRACE_MAPPED_OBSERVATIONS = ("first_paths", "first_eligible_paths", "first_frontiers")
TRACE_STORAGE_FIELDS = ("storage_format", "observation_pool", "logical_trace_sha256")


def _map_trace_observations(objects, transform):
    if not isinstance(objects, dict):
        raise ValueError("Discovery research trace objects must be an object")
    result = {}
    for code, entry in objects.items():
        if not isinstance(entry, dict):
            raise ValueError("Discovery research trace object entry is invalid")
        row = dict(entry)
        for key in TRACE_SINGLE_OBSERVATIONS:
            if key in row and row[key] is not None:
                row[key] = transform(row[key])
        for key in TRACE_MAPPED_OBSERVATIONS:
            if key in row and row[key] is not None:
                if not isinstance(row[key], dict):
                    raise ValueError("Discovery research trace path map is invalid")
                row[key] = {k: transform(v) if v is not None else None for k, v in row[key].items()}
        result[code] = row
    return result


def decode_archive_payload(payload):
    """Expand only the marked physical encoding, validating every reference.

    Legacy archives return unchanged. Unknown/malformed encoded formats fail
    explicitly, never masquerade as an empty research archive.
    """
    trace = payload.get("research_trace") if isinstance(payload, dict) else None
    if not isinstance(trace, dict) or not any(k in trace for k in TRACE_STORAGE_FIELDS):
        return payload
    if trace.get("storage_format") != TRACE_STORAGE_FORMAT:
        raise ValueError("unsupported Discovery research trace storage format")
    pool = trace.get("observation_pool")
    if not isinstance(pool, dict):
        raise ValueError("Discovery observation pool is missing or invalid")
    for key, observation in pool.items():
        if not isinstance(observation, dict) or digest(observation) != key:
            raise ValueError("Discovery observation pool SHA256 mismatch")
    used = set()
    def expand(reference):
        if not isinstance(reference, str) or reference not in pool:
            raise ValueError("Discovery observation pool reference missing or invalid")
        used.add(reference)
        # Each logical observation owns its own dictionary, as with legacy
        # JSON decoding. No mutation on one path may change another path.
        return copy.deepcopy(pool[reference])
    logical = {k: v for k, v in trace.items() if k not in TRACE_STORAGE_FIELDS}
    logical["objects"] = _map_trace_observations(trace.get("objects"), expand)
    if used != set(pool):
        raise ValueError("Discovery observation pool contains unreferenced evidence")
    if digest(logical) != trace.get("logical_trace_sha256"):
        raise ValueError("Discovery logical research trace SHA256 mismatch")
    return {**payload, "research_trace": logical}


def encode_archive_payload(payload):
    """Losslessly intern full canonical JSON observations in the same day file."""
    payload = decode_archive_payload(payload)
    trace = payload.get("research_trace") if isinstance(payload, dict) else None
    if not isinstance(trace, dict) or not isinstance(trace.get("objects"), dict):
        return payload
    pool = {}
    def intern(observation):
        if not isinstance(observation, dict):
            raise ValueError("Discovery observation must be an object")
        key = digest(observation)
        prior = pool.setdefault(key, observation)
        if prior != observation:
            raise ValueError("Discovery observation SHA256 collision")
        return key
    physical = {**trace, "objects": _map_trace_observations(trace["objects"], intern),
                "storage_format": TRACE_STORAGE_FORMAT, "observation_pool": pool,
                "logical_trace_sha256": digest(trace)}
    return {**payload, "research_trace": physical}


def read_archive_path(path):
    """Strict physical read used by rebase; errors must abort publication."""
    return decode_archive_payload(json.loads(path.read_text(encoding="utf-8")))


def write_archive_path(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = encode_archive_payload(payload)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(encoded, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(path)


def sessions(root: Path):
    c = read(root / "config/market/a_share_trading_calendar_2026.json", {})
    try:
        start, end = date.fromisoformat(c["coverage_start"]), date.fromisoformat(c["coverage_end"])
        closed = set(c["closed_dates"])
        result = []
        while start <= end:
            if start.weekday() < 5 and start.isoformat() not in closed:
                result.append(start.isoformat())
            start += timedelta(days=1)
        return result
    except (KeyError, ValueError, TypeError):
        return []


def daily_path(root, day):
    return root / ARCHIVE / f"{day}.json"


def archive(root, day):
    path = daily_path(root, day)
    if not path.exists():
        return {}
    x = read_archive_path(path)
    if not isinstance(x, dict) or x.get("market_date") != day:
        raise ValueError(f"invalid Discovery day archive identity: {day}")
    return x


def write_archive(root, day, payload):
    p = daily_path(root, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and not archive(root,day):
        raise ValueError(f"cannot overwrite malformed Discovery day archive: {day}")
    if payload.get("market_date") != day:
        raise ValueError("Discovery archive write market-date mismatch")
    write_archive_path(p, payload)


def verified_packet(root, day, packet):
    """A daily quote packet is usable only with its actual PASS close source."""
    if not isinstance(packet, dict) or packet.get("market_date") != day or packet.get("source") != "TENCENT_QQ":
        return {}
    try:
        t = datetime.fromisoformat(packet["source_snapshot_as_of_beijing"])
        if t.tzinfo is None or t.astimezone(BEIJING).date().isoformat() != day:
            return {}
        snap = read(root / "data/market/snapshots" / t.astimezone(BEIJING).strftime("%Y-%m-%d_%H%M%S.json"), {})
        if (snap.get("market_date") != day or snap.get("node") != "close" or snap.get("quality_status") != "PASS"
                or snap.get("effective_market_time_beijing") != day + "T15:00:00+08:00"
                or digest(snap) != packet.get("source_snapshot_digest")):
            return {}
        bars = {}
        for code, b in (packet.get("bars") or {}).items():
            if not isinstance(b, dict) or b.get("date") != day or b.get("_provider") != "tencent_qq_verified_close_reference":
                continue
            if b.get("effective_market_time_beijing") != day + "T15:00:00+08:00":
                continue
            o,h,l,c,prev,vol,amt = (number(b.get(k)) for k in ("open","high","low","close","prev_close","volume","amount"))
            if None in (o,h,l,c,prev,vol,amt) or not 0 < l <= min(o,c) <= max(o,c) <= h or min(prev,vol,amt) <= 0:
                continue
            bars[str(code)] = b
        return {**packet, "bars": bars}
    except (KeyError, ValueError, TypeError, AttributeError):
        return {}


def provider_suffix(rows, dates):
    """Contiguous same-provider suffix, anchored at its actual completed end."""
    if not isinstance(rows, list) or not dates:
        return []
    by = {}
    allowed=set(dates)
    for b in rows:
        if not isinstance(b, dict) or b.get("date") not in allowed:
            continue
        d = b["date"]
        if d in by:
            return []  # duplicate dates cannot certify a seed
        by[d] = b
    if not by:
        return []
    end = max(by)
    provider = by[end].get("_provider")
    if not provider or provider == "PRICE_BRIDGE":
        return []
    out = []
    following = None
    for d in reversed(dates[:dates.index(end)+1]):
        b = by.get(d)
        if not b or b.get("_provider") != provider or not (number(b.get("close")) or 0) > 0:
            break
        if following and following.get("prev_close") is not None and not equal_price(b.get("close"), following.get("prev_close")):
            break
        out.append(b); following = b
        if len(out) >= MAX_HISTORY:
            break
    return out[::-1]


def load_rolling_inputs(root, market_date, completed_dates):
    """Read original immutable daily packets and most recent provider seeds.

    Current-run future days and post-cutoff bars are excluded. No provider
    request is needed for a price chain that can be advanced from valid closes.
    """
    dates = list(completed_dates)
    if not dates:
        return {}, {}, {}
    # Up to 90 prior trading dates suffice for 65-session analysis; include
    # today's captured history, but never today's bar for an intraday anchor.
    calendar = sessions(root)
    scan = [d for d in calendar if d <= market_date][-91:]
    seeds, packets, short = {}, {}, {}
    allowed_dates = [d for d in calendar if d <= dates[-1]][-180:]
    for day in reversed(scan):
        p = archive(root, day)
        if not p:
            continue
        for code, rows in (p.get("histories") or {}).items():
            suffix = provider_suffix(rows, allowed_dates)
            if not suffix or suffix[-1]["date"] > day:
                continue
            rank = (suffix[-1]["date"], len(suffix))
            if code not in seeds or rank > (seeds[code][-1]["date"], len(seeds[code])):
                seeds[code] = suffix
            # Keep a full older seed if a newer short series exists. Its
            # later extension is price-only until genuinely validated.
            if len(suffix) >= MIN_FULL and (code not in short or rank > (short[code][-1]["date"], len(short[code]))):
                short[code] = suffix
        if day in dates:
            ref = verified_packet(root, day, p.get("broad_close_reference"))
            if ref.get("bars"):
                packets[day] = ref
    return seeds, packets, short


def price_bridge(seed, packets, code, completed_dates, prev_close):
    """Return a provenance-preserving price-only sequence, never mixed volume.

    Exact prior-close link is required on every new session. No missing date,
    corporate-action discontinuity or future bar is silently interpolated.
    """
    if not completed_dates:
        return [], {}
    seed = provider_suffix(seed, completed_dates)
    target = completed_dates[-1]
    start = seed[-1]["date"] if seed else None
    bars = [dict(b) for b in seed]
    if not bars:
        # Start with the longest terminal valid close-only run.
        for day in completed_dates:
            b = (packets.get(day, {}).get("bars") or {}).get(code)
            if not b:
                bars = []
                continue
            if bars and not equal_price(b.get("prev_close"), bars[-1]["close"]):
                bars = []
            bars.append(dict(b))
    else:
        for day in completed_dates[completed_dates.index(start)+1:]:
            b = (packets.get(day, {}).get("bars") or {}).get(code)
            if not b or not equal_price(b.get("prev_close"), bars[-1]["close"]):
                return [], {"status":"GAP_OR_PRICE_DISCONTINUITY", "missing_or_conflicting_date": day, "seed_through":start}
            bars.append(dict(b))
    if not bars or bars[-1]["date"] != target or not equal_price(bars[-1].get("close"), prev_close):
        return [], {"status":"CURRENT_PREV_CLOSE_NOT_MATCHED", "seed_through":start}
    if len(bars) < 6:
        return [], {"status":"INSUFFICIENT_CONTIGUOUS_PRICE_HISTORY","sample_count":len(bars),"seed_through":start}
    added = [b["date"] for b in bars if b.get("_provider") == "tencent_qq_verified_close_reference"]
    return bars, {"status":"CONFIRMED_PRICE_ONLY", "seed_through":start,
                  "seed_provider":seed[-1].get("_provider") if seed else None,
                  "through":target,"sample_count":len(bars),"close_reference_dates":added,
                  "close_reference_digests":{d:packets[d]["source_snapshot_digest"] for d in added if d in packets},
                  "volume_amount_boundary":"NO_CROSS_PROVIDER_VOLUME_AMOUNT_TREND_OR_FULL_HISTORY_ADMISSION"}


def merge_incremental(seed, fetched, completed_dates, prev_close):
    """Same raw provider only, overlapping raw close/OHLC verification."""
    if not seed or not fetched:
        return []
    # Use explicit dates rather than trusting provider order.
    provider = seed[-1].get("_provider")
    if not provider or any(b.get("_provider") != provider for b in seed + fetched):
        return []
    s = {b["date"]:b for b in seed};f = {b["date"]:b for b in fetched}
    if len(s)!=len(seed) or len(f)!=len(fetched) or seed[-1]["date"] not in f:
        return []
    for day in set(s)&set(f):
        for k in ("open","high","low","close"):
            if not equal_price(s[day].get(k),f[day].get(k)):
                return []
        for k in ("volume","amount"):
            a,b=number(s[day].get(k)),number(f[day].get(k))
            if a is not None and b is not None and not math.isclose(a,b,rel_tol=1e-6,abs_tol=.01):
                return []
    joined=provider_suffix([v for k,v in sorted({**s,**f}.items())], completed_dates)
    return joined if joined and joined[-1]["date"]==completed_dates[-1] and equal_price(joined[-1]["close"],prev_close) else []


def _earliest(a, b):
    if not a:
        return b
    if not b:
        return a
    return min((a,b),key=lambda x:(x.get("formed_at_beijing",""),x.get("source_snapshot_identity","")))


def _merge_trace(a, b):
    """Retain compact first object/path/validation/highlight evidence by identity."""
    nodes=dict(a.get("nodes") or {})
    for key,row in (b.get("nodes") or {}).items():
        nodes[key]=_earliest(nodes.get(key),row)
    objects=dict(a.get("objects") or {})
    for code,row in (b.get("objects") or {}).items():
        old=objects.get(code) or {}
        paths=dict(old.get("first_paths") or {})
        for path,v in (row.get("first_paths") or {}).items():
            paths[path]=_earliest(paths.get(path),v)
        legal_paths=dict(old.get("first_eligible_paths") or {})
        for path,v in (row.get("first_eligible_paths") or {}).items():
            legal_paths[path]=_earliest(legal_paths.get(path),v)
        frontiers=dict(old.get("first_frontiers") or {})
        for key,v in (row.get("first_frontiers") or {}).items():
            frontiers[key]=_earliest(frontiers.get(key),v)
        merged={"first":_earliest(old.get("first"),row.get("first")),"first_paths":paths,"first_eligible_paths":legal_paths}
        latest=[v for v in (old.get("latest"),row.get("latest")) if v]
        if latest:
            merged["latest"]=max(latest,key=lambda x:(x.get("formed_at_beijing",""),x.get("source_snapshot_identity","")))
        if frontiers:merged["first_frontiers"]=frontiers
        for key in ("first_validated","first_candidate","first_eligible","first_formal_handoff"):
            v=_earliest(old.get(key),row.get(key))
            if v:merged[key]=v
        objects[code]=merged
    return {"nodes":nodes,"objects":objects}


def _trace_packet(artifact, snap_path, identity, stamp, day):
    raw=(artifact.get("discovery") or {}).get("research_trace")
    if not isinstance(raw,dict) or raw.get("detail_scope")=="VERIFIED_DAILY_ARCHIVE_FULL_TRACE" or not isinstance(raw.get("objects"),list):
        return {}
    objects={}
    for item in raw["objects"]:
        if not isinstance(item,dict) or not item.get("code"):continue
        code=str(item["code"])
        if code in objects:
            # Duplicates cannot certify a complete universe.
            return {}
        paths=sorted(set(str(x) for x in item.get("paths") or [] if isinstance(x,str) and x))
        proof=item.get("quote_time_evidence") or {}
        eligible=bool(item.get("economic_eligible") is not False and proof.get("status")=="DIRECTIONAL_ELIGIBLE" and
                      str(proof.get("effective_market_time_beijing") or "").startswith(day) and
                      (number(item.get("price")) or 0)>0)
        row={"code":code,"name":item.get("name"),"exposure_key":str(item.get("exposure_key") or ""),
             "signal_price":item.get("price"),"quote_time_evidence":proof,"path_frontier":item.get("path_frontier") or {},
             "features":item.get("features") if isinstance(item.get("features"),dict) else {},
             "paths":paths,"validated":item.get("validated"),"candidate":item.get("candidate"),
             "is_holding":bool(item.get("is_holding") or item.get("holding") or item.get("object_role")=="HOLDING"),
             "economic_eligible":item.get("economic_eligible"),
             "formal_handoff_candidate":item.get("formal_handoff_candidate"),
             "reason":str(item.get("reason") or ""),"quote_eligible":eligible,
             "formed_at_beijing":stamp,"source_snapshot_identity":identity,"source_snapshot":snap_path}
        entry={"first":row,"latest":row,"first_paths":{path:row for path in paths}}
        if eligible:
            entry["first_eligible"]=row
            entry["first_eligible_paths"]={path:row for path in paths}
            frontier={}
            for h,values in (item.get("path_frontier") or {}).items():
                if h not in {"T+5","T+10"} or not isinstance(values,dict):continue
                for path,rank in values.items():
                    if path in paths and isinstance(rank,int) and 1<=rank<=6:
                        frontier[f"{h}:{path}"]={**row,"frontier_rank":rank}
            if frontier:entry["first_frontiers"]=frontier
        if item.get("validated") is True:entry["first_validated"]=row
        if item.get("candidate") is True:entry["first_candidate"]=row
        if item.get("formal_handoff_candidate") is True:entry["first_formal_handoff"]=row
        objects[code]=entry
    node={"formed_at_beijing":stamp,"source_snapshot_identity":identity,"source_snapshot":snap_path,
          "coverage_status":raw.get("coverage_status"),"object_count":len(objects),
          "candidate_count":sum(v["first"]["candidate"] is True for v in objects.values()),
          "candidate_status_unknown_count":sum(v["first"]["candidate"] not in (True,False) for v in objects.values())}
    return {"nodes":{identity:node},"objects":objects}



def compact_research_trace_for_publication(root, artifact):
    """Keep full first/latest evidence in the existing daily archive.

    The live result presents every object's compact stage plus full
    highlighted/priority evidence. Never discard details unless the exact
    input snapshot's full object traces have been read back. A compact prior
    live artifact is not reinterpreted as a new full trace on the next write.
    """
    discovery=artifact.get("discovery") or {}
    trace=discovery.get("research_trace")
    if not isinstance(trace,dict) or not isinstance(trace.get("objects"),list):
        return "NOT_APPLICABLE"
    if trace.get("detail_scope")=="VERIFIED_DAILY_ARCHIVE_FULL_TRACE":
        return "ALREADY_COMPACT"
    day=str(artifact.get("market_date") or "")
    identity=str(artifact.get("source_snapshot_identity") or "")
    archived=(archive(root,day).get("research_trace") or {})
    node=(archived.get("nodes") or {}).get(identity) or {}
    rows=trace["objects"]
    if not identity or node.get("object_count")!=len(rows):
        return "FULL_TRACE_RETAINED_ARCHIVE_READBACK_PENDING"
    actual=archived.get("objects") or {}
    for item in rows:
        code=str(item.get("code") or "")
        latest=(actual.get(code) or {}).get("latest") or {}
        if (latest.get("source_snapshot_identity")!=identity
                or latest.get("features")!=(item.get("features") or {})
                or latest.get("paths")!=sorted(set(p for p in item.get("paths") or [] if isinstance(p,str) and p))
                or latest.get("signal_price")!=item.get("price")
                or latest.get("quote_time_evidence")!=(item.get("quote_time_evidence") or {})
                or latest.get("path_frontier")!=(item.get("path_frontier") or {})
                or any(latest.get(k)!=item.get(k) for k in ("validated","candidate","formal_handoff_candidate","economic_eligible"))):
            return "FULL_TRACE_RETAINED_ARCHIVE_READBACK_PENDING"
    keys=("code","name","exposure_key","paths","path_frontier","validated","candidate","formal_handoff_candidate",
          "held","is_holding","economic_eligible","reason","price","quote_time_evidence")
    discovery["research_trace"]={
        **{k:v for k,v in trace.items() if k!="objects"},
        "objects":[{k:item[k] for k in keys if k in item} for item in rows],
        "detail_scope":"VERIFIED_DAILY_ARCHIVE_FULL_TRACE",
        "archive_path":f"data/market/discovery_history/{day}.json",
        "archive_node_identity":identity,
        "archive_object_count":len(rows),
    }
    return "FULL_TRACE_READ_BACK_COMPACT_PUBLICATION"


def merge_research_fields(current, incoming):
    """Merge only commutative research/cooldown fields during publication rebase."""
    current, incoming = decode_archive_payload(current), decode_archive_payload(incoming)
    result = {}
    first = dict(current.get("research_first_seen") or {})
    for key, row in (incoming.get("research_first_seen") or {}).items():
        prior=first.get(key)
        # Source identity tie does not overwrite original evidence. The earliest
        # actually observed timestamp, not later reinterpretation, owns the hypothesis.
        if not prior or (row.get("formed_at_beijing",""),row.get("source_snapshot_identity","")) < (prior.get("formed_at_beijing",""),prior.get("source_snapshot_identity","")):
            first[key]=row
    if first:
        result["research_first_seen"]=first
    outcomes=dict(current.get("research_outcomes") or {})
    for key,row in (incoming.get("research_outcomes") or {}).items():
        old=outcomes.get(key)
        # A concurrent pending outcome cannot replace observed evidence. If a
        # genuinely earlier first-sighting arrives, only its matching outcome
        # is valid (and is recomputed on the next close if not present).
        signal=first.get(row.get("signal_key"))
        if not signal or row.get("source_snapshot_identity")!=signal.get("source_snapshot_identity"):
            continue
        if not old or old.get("source_snapshot_identity")!=row.get("source_snapshot_identity") or (
                old.get("status")!="OBSERVED" and row.get("status")=="OBSERVED"):
            outcomes[key]=row
        elif old.get("status")!="OBSERVED" and row.get("status")!="OBSERVED" and row.get("checked_through","")>old.get("checked_through",""):
            outcomes[key]=row
    outcomes={k:v for k,v in outcomes.items() if first.get(v.get("signal_key"),{}).get("source_snapshot_identity")==v.get("source_snapshot_identity")}
    if outcomes or "research_outcomes" in current or "research_outcomes" in incoming:
        result["research_outcomes"]=outcomes
    # Cohort comparisons are tied to the exact frozen first-seen set. A
    # rebase that restores an earlier record/new code invalidates a receipt
    # rather than reporting stale missed-winner counts. Next close recomputes.
    coverage={}
    first_digest=digest(first)
    for candidates in (current.get("research_coverage") or {}, incoming.get("research_coverage") or {}):
        for key,row in candidates.items():
            if row.get("first_seen_digest") != first_digest:
                continue
            old=coverage.get(key)
            rank=lambda r: (r.get("status")=="OBSERVED_COHORT", r.get("rank_coverage_count",0),
                            r.get("checked_through",""))
            if old is None or rank(row)>=rank(old):
                coverage[key]=row
    if coverage or "research_coverage" in current or "research_coverage" in incoming:
        result["research_coverage"]=coverage
    trace=_merge_trace(current.get("research_trace") or {},incoming.get("research_trace") or {})
    if trace.get("nodes"):
        result["research_trace"]=trace
        trace_digest=digest(trace)
        mature={}
        for candidates in (current.get("research_trace_outcomes") or {},incoming.get("research_trace_outcomes") or {}):
            for key,row in candidates.items():
                if row.get("trace_digest")!=trace_digest:continue
                old=mature.get(key) or {}
                rank=lambda r:(r.get("status")=="OBSERVED_TRACE_COHORT",r.get("observed_count",0),r.get("checked_through",""))
                if rank(row)>=rank(old):mature[key]=row
        if mature or "research_trace_outcomes" in current or "research_trace_outcomes" in incoming:
            result["research_trace_outcomes"]=mature
    attempts=dict(current.get("maintenance_attempts") or {})
    for code,row in (incoming.get("maintenance_attempts") or {}).items():
        prior=attempts.get(code,{})
        if (row.get("target_date",""),row.get("attempted_at_beijing","")) >= (prior.get("target_date",""),prior.get("attempted_at_beijing","")):
            attempts[code]=row
    if attempts:
        result["maintenance_attempts"]=attempts
    return result


def record_first_seen(root, artifact):
    """Archive only actual, bound candidate facts; never infer missing old pulses."""
    day=artifact.get("market_date")
    snap_path=artifact.get("latest_snapshot")
    identity=artifact.get("source_snapshot_identity")
    stamp=artifact.get("generated_at_beijing")
    if not day or not snap_path or not identity or not stamp or Path(snap_path).parent!=Path("data/market/snapshots") or Path(snap_path).suffix!=".json":
        return 0
    snap=read(root / snap_path,{})
    if snap.get("market_date")!=day or digest(snap)!=identity:
        return 0
    try:
        observed=datetime.fromisoformat(stamp)
        if observed.tzinfo is None or observed.astimezone(BEIJING).date().isoformat()!=day:
            return 0
    except (ValueError,TypeError):
        return 0
    payload=archive(root,day) or {"schema_version":"1.0","market_date":day,"histories":{}}
    incoming={}
    for item in (artifact.get("discovery") or {}).get("candidates",[]):
        code=item.get("code");path=item.get("opportunity_path")
        spot=item.get("discovery_spot") or {};proof=spot.get("quote_time_evidence") or {}
        if (not code or not path or item.get("object_role")=="HOLDING" or item.get("category")=="HOLDING_EVIDENCE_REVIEW"
                or proof.get("status")!="DIRECTIONAL_ELIGIBLE" or not (number(spot.get("price")) or 0)>0
                or not str(proof.get("effective_market_time_beijing") or "").startswith(day)):
            continue
        key=f"{code}:{path}"
        incoming[key]={"code":code,"name":item.get("name"),"path":path,"tier":item.get("candidate_selection_tier"),
            "recommendation_status":item.get("recommendation_status"),"formed_at_beijing":stamp,
            "source_snapshot":snap_path,"source_snapshot_identity":identity,
            "signal_price":spot["price"],"effective_market_time_beijing":proof["effective_market_time_beijing"],
            "quote_time_evidence":proof,"exposure_key":item.get("exposure_key"),
            "completed_session_features":item.get("completed_session_features"),
            "active_early_evidence":item.get("active_early_evidence"),"research_path_evidence":item.get("research_path_evidence"),
            "admission_basis":item.get("admission_basis"),"maturity":item.get("opportunity_maturity"),
            "scope":"FIRST_RECORDED_UNDER_RESEARCH_CONTRACT_NOT_FIRST_EVER_NOT_TRADE"}
    trace=_trace_packet(artifact,snap_path,identity,stamp,day)
    fields=merge_research_fields(payload,{"research_first_seen":incoming,"research_trace":trace})
    if any(payload.get(k)!=v for k,v in fields.items()):
        payload.update(fields);write_archive(root,day,payload)
    return len(incoming)


def _cohort_research_receipt(first, cohort, horizon, anchor_date, target, packet_digests):
    """Rank the legally observable symbol cohort, never infer unrecorded decisions.

    This is a label for later realized price behavior. The original candidate
    set is fixed at the anchor date. Holdings, ineligible ETFs and absent
    earlier pulses cannot be classified as missed opportunities from this.
    """
    first_codes={str(v.get("code")) for v in first.values() if v.get("code")}
    receipt={"horizon":horizon,"anchor_market_date":anchor_date,"target_market_date":target,
             "first_seen_digest":digest(first),"first_recorded_code_count":len(first_codes),
             "rank_coverage_count":len(cohort),"close_packet_digests":packet_digests,
             "scope":"OBSERVABLE_CONTIGUOUS_SYMBOL_CLOSE_COHORT_NOT_ELIGIBLE_FULL_MARKET_NOT_TRADE"}
    if not cohort:
        return {**receipt,"status":"PENDING_EVIDENCE"}
    ranked=sorted(cohort,key=lambda code:(-cohort[code],code))
    cutoff=cohort[ranked[max(0,math.ceil(len(ranked)*.10)-1)]]
    # Include exact ties at the observed 10% boundary.
    winners=[code for code in ranked if cohort[code]>=cutoff]
    recorded=first_codes.intersection(cohort)
    hits=[code for code in winners if code in recorded]
    not_recorded=[code for code in winners if code not in recorded]
    return {**receipt,"status":"OBSERVED_COHORT","top_decile_cutoff_return_pct":cutoff*100,
            "winner_code_count":len(winners),"first_recorded_observable_count":len(recorded),
            "first_recorded_without_cohort_evidence_codes":sorted(first_codes.difference(cohort)),
            "recorded_winner_codes":hits,"unrecorded_winner_codes":not_recorded,
            "recorded_winner_count":len(hits),"unrecorded_winner_count":len(not_recorded),
            "interpretation":"Unrecorded in the durable first-seen contract is not a proven eligible missed opportunity; no past decision is reconstructed."}


def research_objectives(sample):
    """Independent retrospective labels, not a trade signal or composite score.

    Missing evidence is unknown. Excursion balance does not imply a realizable
    trade: the order of intraday high/low is not known from daily bars.
    """
    endpoint = number(sample.get("endpoint_return_pct"))
    mfe, mae = number(sample.get("mfe_pct")), number(sample.get("mae_pct"))
    leader = sample.get("relative_leader")
    return {
        "positive_endpoint": endpoint > 0 if endpoint is not None else None,
        "relative_leader": leader if isinstance(leader, bool) else None,
        "favorable_excursion": (max(0, mfe) > max(0, -mae)) if mfe is not None and mae is not None else None,
    }


def _trace_outcome(trace, byday, day, target, horizon, packets, window, through, payloads=None):
    """Use only frozen trace members and contiguous verified closes."""
    nodes=trace.get("nodes") or {}
    groups={}; unknown=[]
    for code,entry in (trace.get("objects") or {}).items():
        first=entry.get("first_eligible") or {}
        exposure=first.get("exposure_key")
        bars=[m.get(code) for m in byday]
        if not exposure:
            unknown.append(code);continue
        # Keep the anchor universe intact when a proxy later lacks evidence.
        # The choice of representative must not depend on which outcomes exist.
        valid=all(bars) and all(equal_price(bars[k-1]["close"],bars[k]["prev_close"]) for k in range(1,len(bars)))
        amount=number((first.get("features") or {}).get("anchor_amount"))
        if amount is None and bars[0]:
            amount=number(bars[0].get("amount"))
        # The first quote may precede legal feature acquisition. Use only
        # the first actual validated feature observation on this same anchor,
        # retaining its own timestamp and snapshot rather than backdating it.
        feature_source=entry.get("first_validated") or first
        sample={**first,"features":feature_source.get("features") or {},
                "feature_formed_at_beijing":feature_source.get("formed_at_beijing"),
                "feature_source_snapshot_identity":feature_source.get("source_snapshot_identity"),
                "anchor_market_date":day,"target_market_date":target,"horizon":horizon,
                "anchor_amount":amount,"outcome_observed":valid,
                "candidate":bool(entry.get("first_candidate")),"validated":bool(entry.get("first_validated")),
                "formal_handoff_candidate":bool(entry.get("first_formal_handoff")),
                "paths":sorted((entry.get("first_eligible_paths") or {}).keys()),
                "frontier_paths":sorted(k.split(":",1)[1] for k in (entry.get("first_frontiers") or {}) if k.startswith(f"T+{horizon}:")),
                "path_features":{path:v.get("features") or {} for path,v in (entry.get("first_eligible_paths") or {}).items()}}
        if valid:
            anchor=bars[0]["close"];final=bars[-1]["close"]
            sample.update(endpoint_return_pct=(final/anchor-1)*100,
                          mfe_pct=(max(b["high"] for b in bars[1:])/anchor-1)*100,
                          mae_pct=(min(b["low"] for b in bars[1:])/anchor-1)*100)
        else:
            unknown.append(code)
        groups.setdefault(exposure,[]).append(sample)
    representatives=[]
    for exposure,items in sorted(groups.items()):
        # Choose a representative by an anchor-known liquidity measure,
        # never by future return. Fixed code order is the unknown/tie fallback.
        leader=sorted(items,key=lambda r:(-(r["anchor_amount"] or 0),r["code"]))[0]
        if not leader["outcome_observed"]:
            # Heal a missing broad close only from complete same-provider
            # history with a legally observed canonical endpoint and
            # exact matching overlaps. Never substitute another proxy.
            code=leader["code"]
            known_endpoint=code in byday[0] or code in byday[-1]
            if known_endpoint:
                candidates=[(source_day,source) for source_day,source in sorted((payloads or {}).items())
                            if source_day>=target and code in (source.get("histories") or {})]
                for source_day,source in candidates[:4]:
                    h=provider_suffix((source.get("histories") or {}).get(code),window)
                    if len(h)!=len(window) or h[-1]["date"]!=target:continue
                    known=[(v,packet[code]) for v,packet in zip(h,byday) if code in packet]
                    if (not known or any(not equal_price(v["close"],b["close"]) for v,b in known)
                            or any(not (0<(number(v.get("low")) or 0)<=(number(v.get("close")) or 0)<=(number(v.get("high")) or 0)) for v in h)):
                        continue
                    anchor=h[0]["close"]
                    leader={**leader,"outcome_observed":True,
                            "endpoint_return_pct":(h[-1]["close"]/anchor-1)*100,
                            "mfe_pct":(max(b["high"] for b in h[1:])/anchor-1)*100,
                            "mae_pct":(min(b["low"] for b in h[1:])/anchor-1)*100,
                            "provider_history_proof":{"archive_date":source_day,"provider":h[-1]["_provider"],
                                "window_digest":digest(h),"matched_canonical_dates":[v["date"] for v,b in known]}}
                    unknown=[v for v in unknown if v!=code]
                    break
            if not leader["outcome_observed"]:
                continue  # missing representative cannot be replaced ex post
        representatives.append({**leader,"group_paths":sorted({x for r in items for x in r["paths"]}),
                                "group_frontier_paths":sorted({x for r in items for x in r["frontier_paths"]}),
                                "group_candidate":any(r["candidate"] for r in items if not r.get("is_holding")),
                                "group_validated":any(r["validated"] for r in items if not r.get("is_holding")),
                                "group_holding_only":all(r.get("is_holding") for r in items),
                                "observable_proxy_count":sum(bool(r["outcome_observed"]) for r in items),
                                "proxy_selection_basis":"ANCHOR_CLOSE_AMOUNT_THEN_FIXED_CODE",
                                "proxy_control_codes":sorted(r["code"] for r in items if r["code"]!=leader["code"])})
    ranked=sorted(representatives,key=lambda r:(-r["endpoint_return_pct"],r["exposure_key"]))
    receipt={"status":"PENDING_EVIDENCE","trace_digest":digest(trace),"anchor_market_date":day,
             "target_market_date":target,"horizon":horizon,"checked_through":through,
             "observed_count":len(ranked),"unknown_code_count":len(unknown),"unknown_codes":sorted(unknown),
             "node_count":len(nodes),"candidate_count":sum(bool(v.get("first_candidate")) for v in (trace.get("objects") or {}).values()),
             "close_packet_digests":{d:packets[d]["source_snapshot_digest"] for d in window if d in packets},
             "scope":"RECORDED_TRACE_CONTIGUOUS_CLOSE_DEDUP_TOPIC_COHORT_NOT_TRADES"}
    if not ranked:return receipt
    n=len(ranked)
    median=(ranked[(n-1)//2]["endpoint_return_pct"]+ranked[n//2]["endpoint_return_pct"])/2
    cutoff=ranked[max(0,math.ceil(n*.10)-1)]["endpoint_return_pct"]
    complete=all(v.get("coverage_status")=="COMPLETE" and not v.get("candidate_status_unknown_count") for v in nodes.values())
    paths={};frontiers={}
    for sample in ranked:
        relative_leader=sample["endpoint_return_pct"]>=cutoff
        positive_return=sample["endpoint_return_pct"]>0
        winner=positive_return and relative_leader
        sample.update(winner=winner,relative_leader=relative_leader,positive_return=positive_return)
        sample["research_objectives"] = research_objectives(sample)
        sample["relative_return_pct"]=sample["endpoint_return_pct"]-median
        # Not highlighted is a recorded-node observation, not proof of a
        # miss on unrecorded nodes or in the unobserved market.
        sample["recognition_stage"]=(
            "HIGHLIGHTED" if sample["group_candidate"] else
            "HOLDING_RESEARCH_ONLY" if sample["group_holding_only"] else
            "VALIDATED_NOT_HIGHLIGHTED_ON_RECORDED_NODES" if sample["group_paths"] and sample["group_validated"] else
            "PATH_MATCH_NOT_VALIDATED_ON_RECORDED_NODES" if sample["group_paths"] else
            "NO_PATH_MATCH_ON_RECORDED_NODES" if sample["group_validated"] else
            "UNKNOWN_INCOMPLETE_TRACE")
        for stats_bucket,key in ((paths,"group_paths"),(frontiers,"group_frontier_paths")):
            for path in sample[key]:
                score=stats_bucket.setdefault(path,{"observed":0,"hits":0,"relative_sum":0.,"mfe_sum":0.,"mae_sum":0.})
                score["observed"]+=1;score["hits"]+=int(winner)
                score["relative_sum"]+=sample["relative_return_pct"]
                score["mfe_sum"]+=sample["mfe_pct"]
                score["mae_sum"]+=sample["mae_pct"]
    hits=sum(x["winner"] for x in ranked)
    receipt.update(status="OBSERVED_TRACE_COHORT",samples=ranked,paths=paths,frontier_paths=frontiers,winner_count=hits,
                   relative_leader_count=sum(x["relative_leader"] for x in ranked),
                   positive_return_count=sum(x["positive_return"] for x in ranked),
                   objective_definition="INDEPENDENT_ENDPOINT_RELATIVE_AND_EXCURSION_LABELS; NOT_EXECUTABLE_PNL",
                   winner_definition="LEGACY_POSITIVE_ENDPOINT_AND_OBSERVED_TOP_DECILE",
                   cohort_base_hit_rate=hits/n,cohort_median_return_pct=median,top_decile_cutoff_return_pct=cutoff,
                   cohort_mfe_sum=sum(x["mfe_pct"] for x in ranked),
                   highlighted_winner_count=sum(x["winner"] and x["group_candidate"] for x in ranked),
                   trace_node_coverage_complete=complete)
    return receipt


def load_mature_research_learning(root, decision_date):
    """Read only outcomes already mature before the current decision date."""
    paths={};frontier_paths={};samples=[]
    calendar=sessions(root)
    prior=[d for d in calendar if d<decision_date]
    # A current node can consume no label ending today. Limit each horizon to
    # the recent 20 mature trading anchors (at most 25 daily archive reads
    # across T+5/T+10), with explicit coverage for missing outcomes.
    windows={f"T+{h}":set(prior[:-h][-20:]) for h in (5,10)}
    eligible_dates=sorted(set().union(*windows.values()))
    coverage={key:{"window_anchor_count":len(days),"observed_anchor_count":0,
                   "first_anchor":min(days,default=None),"last_anchor":max(days,default=None)}
              for key,days in windows.items()}
    for day in eligible_dates:
        p=archive(root,day);trace=p.get("research_trace") or {}
        if not trace:continue
        for key,row in (p.get("research_trace_outcomes") or {}).items():
            if (day not in windows.get(key,set()) or row.get("trace_digest")!=digest(trace) or row.get("status")!="OBSERVED_TRACE_COHORT"
                    or not row.get("target_market_date") or row["target_market_date"]>=decision_date
                    or not row.get("checked_through") or row["checked_through"]>=decision_date):
                continue
            coverage[key]["observed_anchor_count"]+=1
            samples.extend(row.get("samples") or [])
            # Read old immutable samples too. Never backfill missing labels as
            # losses, and compare each path against the same observed cohort.
            cohort = row.get("samples") or []
            objectives = [(sample, research_objectives(sample)) for sample in cohort]
            for target, field in ((paths,"paths"),(frontier_paths,"frontier_paths")):
                for path,score in (row.get(field) or {}).items():
                    total=target.setdefault(path,{}).setdefault(key,{"observed":0,"hits":0,"dates":[],"base_observed":0,"base_hits":0,
                                  "return_evidence_count":0,"relative_sum":0.,"mfe_sum":0.,"mae_sum":0.,
                                  "base_mfe_count":0,"base_mfe_sum":0.})
                    total["observed"]+=score["observed"];total["hits"]+=score["hits"]
                    total["dates"].append(day)
                    objective_totals = total.setdefault("objectives", {})
                    membership = "group_paths" if field == "paths" else "group_frontier_paths"
                    for objective in ("positive_endpoint", "relative_leader", "favorable_excursion"):
                        base = [labels[objective] for _, labels in objectives if labels[objective] is not None]
                        matched = [labels[objective] for sample, labels in objectives
                                   if path in (sample.get(membership) or []) and labels[objective] is not None]
                        if not base or not matched:
                            continue
                        dest = objective_totals.setdefault(objective, {"observed": 0, "hits": 0, "base_observed": 0, "base_hits": 0})
                        dest["observed"] += len(matched)
                        dest["hits"] += sum(matched)
                        dest["base_observed"] += len(base)
                        dest["base_hits"] += sum(base)
                    total["base_observed"]+=row["observed_count"];total["base_hits"]+=row["winner_count"]
                    if all(score.get(k) is not None for k in ("relative_sum","mfe_sum","mae_sum")):
                        total["return_evidence_count"]+=score["observed"]
                        for k in ("relative_sum","mfe_sum","mae_sum"):total[k]+=score[k]
                    if row.get("cohort_mfe_sum") is not None:
                        total["base_mfe_count"]+=row["observed_count"]
                        total["base_mfe_sum"]+=row["cohort_mfe_sum"]
    # Prefer the actual path priority frontier when it exists. Older recorded
    # broad-path evidence remains explicitly distinguishable and can still
    # seed exploration; do not silently mix two evaluation populations.
    for path,horizons in paths.items():
        for key,score in list(horizons.items()):
            frontier=(frontier_paths.get(path) or {}).get(key)
            if frontier:
                horizons[key]={**frontier,"evaluation_basis":"ACTUAL_PATH_PRIORITY_FRONTIER",
                               "all_matched_path_observed":score["observed"],"all_matched_path_hits":score["hits"]}
            else:
                score["evaluation_basis"]="BROAD_MATCHED_PATH_EVIDENCE"
    for horizons in paths.values():
        for score in horizons.values():
            for objective in (score.get("objectives") or {}).values():
                objective["edge"] = (objective["hits"]/objective["observed"] -
                                     objective["base_hits"]/objective["base_observed"])
            score["hit_rate"]=score["hits"]/score["observed"] if score["observed"] else None
            score["base_hit_rate"]=score["base_hits"]/score["base_observed"] if score["base_observed"] else None
            n=score["return_evidence_count"]
            score["mean_relative_return_pct"]=score["relative_sum"]/n if n else None
            score["mean_favorable_pct"]=score["mfe_sum"]/n if n else None
            score["mean_adverse_pct"]=score["mae_sum"]/n if n else None
            score["base_mean_favorable_pct"]=score["base_mfe_sum"]/score["base_mfe_count"] if score["base_mfe_count"] else None
    return {"status":"READY" if samples else "INSUFFICIENT_MATURE_TRACE",
            "paths":paths,"samples":samples,"coverage":coverage,"window_mature_anchors_per_horizon":20}


def observation_outcomes(root, through):
    """At verified close, mature actual T+5/T+10 signals using valid daily closes.

    Rank among the observable contiguous-price cohort. No fabricated prices,
    no forward proxy and no simulated fills. Recheck pending gaps naturally.
    """
    cal=sessions(root)
    if through not in cal:
        return {"status":"CALENDAR_UNAVAILABLE","updated":0}
    i=cal.index(through)
    all_days=cal[max(0,i-65):i+1]
    payloads={day:archive(root,day) for day in all_days}
    packets={day:verified_packet(root,day,p.get("broad_close_reference")) for day,p in payloads.items() if p.get("broad_close_reference")}
    updated=0;pending=0;coverage_updated=0;coverage_summaries=[]
    for day,p in payloads.items():
        first=p.get("research_first_seen") or {}
        trace=p.get("research_trace") or {}
        if not first and not trace.get("nodes"):
            continue
        trace_outcomes=dict(p.get("research_trace_outcomes") or {});trace_before=dict(trace_outcomes)
        outcomes=dict(p.get("research_outcomes") or {})
        before=dict(outcomes)
        coverage=dict(p.get("research_coverage") or {});coverage_before=dict(coverage)
        start=cal.index(day)
        for horizon in (5,10):
            if start+horizon>i:continue
            target=cal[start+horizon]
            window=cal[start:start+horizon+1]
            byday=[(packets.get(x) or {}).get("bars") or {} for x in window]
            if trace.get("nodes"):
                key=f"T+{horizon}"
                fresh=_trace_outcome(trace,byday,day,target,horizon,packets,window,through,payloads)
                prior=trace_outcomes.get(key) or {}
                if all(prior.get(k)==v for k,v in fresh.items() if k!="checked_through"):
                    fresh=prior
                trace_outcomes[key]=fresh
            cohort={}
            if all(byday):
                for code in byday[0]:
                    bars=[m.get(code) for m in byday]
                    if all(bars) and all(equal_price(bars[k-1]["close"],bars[k]["prev_close"]) for k in range(1,len(bars))):
                        cohort[code]=bars[-1]["close"]/bars[0]["close"]-1
            receipt=_cohort_research_receipt(first,cohort,horizon,day,target,
                {d:packets[d]["source_snapshot_digest"] for d in window if d in packets})
            ck=f"T+{horizon}"
            existing=coverage.get(ck) or {}
            if existing and all(existing.get(k)==v for k,v in receipt.items()):
                receipt=existing
            else:
                receipt["checked_through"]=through
            coverage[ck]=receipt
            coverage_summaries.append({k:v for k,v in receipt.items() if k in {
                "horizon","anchor_market_date","target_market_date","status","rank_coverage_count",
                "winner_code_count","recorded_winner_count","unrecorded_winner_count"}})
            for key,item in first.items():
                oid=f"{key}:T+{horizon}"
                old=outcomes.get(oid,{})
                if old.get("status")=="OBSERVED" and old.get("source_snapshot_identity")==item.get("source_snapshot_identity"):
                    continue
                code=item["code"]
                result={"signal_key":key,"source_snapshot_identity":item.get("source_snapshot_identity"),"horizon":horizon,
                        "target_market_date":target,"checked_through":through,"scope":"RESEARCH_ONLY_NOT_EXECUTION_PNL"}
                bars=[m[code] for m in byday] if code in cohort else []
                provider_proof=None
                if not bars:
                    # An absent broad close can be healed from a whole later
                    # same-provider completed series, but only with a real
                    # canonical endpoint anchor and no conflicting overlap.
                    for source_day,source in payloads.items():
                        if source_day<target:continue
                        h=provider_suffix((source.get("histories") or {}).get(code),window)
                        if len(h)!=len(window) or h[-1]["date"]!=target:
                            continue
                        known=[(v,m[code]) for v,m in zip(h,byday) if code in m]
                        endpoint_known=code in byday[0] or code in byday[-1]
                        if (not known or not endpoint_known or any(not equal_price(v["close"],b["close"]) for v,b in known)
                                or any(not (0<(number(v.get("low")) or 0)<=(number(v.get("close")) or 0)<=(number(v.get("high")) or 0)) for v in h)):
                            continue
                        bars=h
                        provider_proof={"archive_date":source_day,"provider":h[-1]["_provider"],"window_digest":digest(h),
                                        "matched_canonical_dates":[v["date"] for v,b in known]}
                        break
                if not bars:
                    result.update(status="PENDING_EVIDENCE",missing_or_discontinuous_dates=[d for d,m in zip(window,byday) if code not in m])
                    if not result["missing_or_discontinuous_dates"]:
                        result["missing_or_discontinuous_dates"]=[window[k] for k in range(1,len(window))
                            if not equal_price(byday[k-1][code]["close"],byday[k][code]["prev_close"])]
                    pending+=1
                else:
                    anchor=bars[0]["close"];final=bars[-1]["close"]
                    result.update(status="OBSERVED",anchor_close=anchor,target_close=final,signal_price=item["signal_price"],
                        anchor_close_return_pct=(final/anchor-1)*100,signal_to_target_close_return_pct=(final/item["signal_price"]-1)*100,
                        max_favorable_from_anchor_close_pct=(max(b["high"] for b in bars[1:])/anchor-1)*100,
                        max_adverse_from_anchor_close_pct=(min(b["low"] for b in bars[1:])/anchor-1)*100,
                        relative_rank=1+sum(x>cohort[code] for x in cohort.values()) if code in cohort else None,
                        rank_coverage_count=len(cohort),
                        rank_scope="OBSERVABLE_CONTIGUOUS_DAILY_CLOSE_COHORT_NOT_FULL_MARKET" if code in cohort else "UNAVAILABLE_NO_CONTIGUOUS_CANONICAL_COHORT",
                        outcome_evidence_mode="VALIDATED_WHOLE_PROVIDER_HISTORY" if provider_proof else "VERIFIED_DAILY_CLOSE_PACKETS",
                        provider_history_proof=provider_proof,
                        close_packet_digests={d:packets[d]["source_snapshot_digest"] for d in window if d in packets})
                outcomes[oid]=result
        if outcomes!=before or coverage!=coverage_before or trace_outcomes!=trace_before:
            if trace_outcomes:
                p["research_trace_outcomes"]=trace_outcomes
            if outcomes:
                p["research_outcomes"]=outcomes
            if coverage:
                p["research_coverage"]=coverage
            write_archive(root,day,p)
            updated+=len([k for k,v in outcomes.items() if before.get(k)!=v])
            coverage_updated+=len([k for k,v in coverage.items() if coverage_before.get(k)!=v])
    return {"status":"CHECKED","updated":updated,"pending_evidence":pending,"through":through,
            "cohort_coverage_updated":coverage_updated,"cohort_coverage":coverage_summaries}
