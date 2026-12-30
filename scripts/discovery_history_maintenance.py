"""Existing Discovery daily archive: verified price continuity and research feedback.

Raw provider series and verified close packets remain separate. A price-only
bridge never represents a provider's complete volume/amount history or trading
permission. No new workflow, state file or opportunity producer.
"""
from __future__ import annotations

import hashlib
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
    x = read(daily_path(root, day), {})
    return x if isinstance(x, dict) and x.get("market_date") == day else {}


def write_archive(root, day, payload):
    p = daily_path(root, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and not archive(root,day):
        raise ValueError(f"cannot overwrite malformed Discovery day archive: {day}")
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(p)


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


def merge_research_fields(current, incoming):
    """Merge only commutative research/cooldown fields during publication rebase."""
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
    fields=merge_research_fields(payload,{"research_first_seen":incoming})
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
        if not first:
            continue
        outcomes=dict(p.get("research_outcomes") or {})
        before=dict(outcomes)
        coverage=dict(p.get("research_coverage") or {});coverage_before=dict(coverage)
        start=cal.index(day)
        for horizon in (5,10):
            if start+horizon>i:continue
            target=cal[start+horizon]
            window=cal[start:start+horizon+1]
            byday=[(packets.get(x) or {}).get("bars") or {} for x in window]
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
        if outcomes!=before or coverage!=coverage_before:
            if outcomes:
                p["research_outcomes"]=outcomes
            if coverage:
                p["research_coverage"]=coverage
            write_archive(root,day,p)
            updated+=len([k for k,v in outcomes.items() if before.get(k)!=v])
            coverage_updated+=len([k for k,v in coverage.items() if coverage_before.get(k)!=v])
    return {"status":"CHECKED","updated":updated,"pending_evidence":pending,"through":through,
            "cohort_coverage_updated":coverage_updated,"cohort_coverage":coverage_summaries}
