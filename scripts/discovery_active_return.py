"""Pure point-in-time active-return Discovery research.

All legally observed objects compete on independent research hypotheses;
no holdings, account, action, quantity, capital or formal opportunity gate
is used. A highlight is a bounded presentation of the scan, not its universe.
Thresholds are transparent path hypotheses, not a composite ranking score.
"""
from __future__ import annotations

import hashlib
import math
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from statistics import median
from itertools import zip_longest
from typing import Any

HORIZONS = ("T+5", "T+10")
PATHS = (
    "DEEP_ADJUSTMENT_REVERSAL", "COMPRESSION_RELEASE", "RETURN_ACCELERATION",
    "RELATIVE_STRENGTH_SWITCH", "TREND_CONTINUATION", "TREND_PULLBACK",
    "PARTICIPATION_RECOVERY", "THEME_ROTATION_DIFFUSION", "EXTERNAL_DRIVER", "SHORT_HISTORY_STRUCTURE", "HISTORICAL_ANALOG",
)
BEIJING = timezone(timedelta(hours=8))
MIN_HIGHLIGHTS_HISTORY = 6
MIN_MATURE_PATH_DAYS = 3
MIN_MATURE_PATH_OBSERVATIONS = 5

# These independent research hypotheses deliberately do not require current
# positive return, completed repair, a prior buy permission, or low volatility.
# They can be challenged/qualified by actual future outcomes.
PATH_HYPOTHESES = {
    "DEEP_ADJUSTMENT_REVERSAL": "completed 5d and 20d returns negative; deeper 20d adjustment leads comparison without requiring current recovery",
    "COMPRESSION_RELEASE": "prior 5d normalized daily range <=85% preceding 20d; breakout is confirmation, not prerequisite",
    "RETURN_ACCELERATION": "current 5d return improves >=2pp versus previous nonoverlapping 5d and prior medium structure or current 5d positive",
    "RELATIVE_STRENGTH_SWITCH": "5d relative return improves >=1pp versus preceding 5d and approaches/crosses independent exposure median",
    "TREND_CONTINUATION": "completed 20d relative strength and current 5d trend positive; independent of 60d sign and current-day sign",
    "TREND_PULLBACK": "completed 20d relative strength with short pullback or current decline; no mandatory 60d uptrend",
    "PARTICIPATION_RECOVERY": "comparably sourced current CNY amount reaches prior completed 5d mean and 20d baseline, with independent price setup",
    "THEME_ROTATION_DIFFUSION": ">=2 distinct exposure proxies in a documented/proxy theme improve relative to broad cohort",
    "EXTERNAL_DRIVER": "point-in-time supportive mapped driver with independent object-level price setup; adverse driver remains counter-evidence",
    "SHORT_HISTORY_STRUCTURE": "6–24 certified sessions with actual short-window breakout, material adjustment or intact pullback; no invented medium/long history",
    "HISTORICAL_ANALOG": "fixed transparent historical feature signatures, matched only to matured prior observed exposure outcomes; positive observed discovery edge per horizon, never a return probability",
}


def _n(x):
    try:
        f = float(x)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _pos(x):
    n = _n(x)
    return n if n is not None and n > 0 else None


def _pct(last, first):
    a, b = _pos(last), _pos(first)
    return round((a/b - 1)*100, 6) if a is not None and b is not None else None


def _stamp(value):
    try:
        if isinstance(value, (int,float)):
            return datetime.fromtimestamp(value / 1000 if value >= 1e12 else value, timezone.utc)
        t=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return t if t.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _qreturn(values, n):
    return _pct(values[-1], values[-1-n]) if len(values)>n else None


def _band(value, edges, labels):
    if value is None:
        return None
    return next((label for edge,label in zip(edges,labels) if value <= edge),labels[-1])


def _sign(value):
    if value is None:
        return None
    return "POSITIVE" if value>0 else "NEGATIVE" if value<0 else "FLAT"


def _exposure(row):
    tracking=row.get("_verified_tracking_index") or {}
    if tracking.get("id") and tracking.get("source"):
        return "TRACKING_INDEX:"+str(tracking["id"]).strip().upper(), "SOURCE_BACKED_TRACKING_INDEX"
    if row.get("exposure_key"):
        return str(row["exposure_key"]),str(row.get("exposure_key_basis") or "SUPPLIED_EXPOSURE_PROXY")
    name="".join(str(row.get("name") or "").upper().split())
    for marker in ("ETF","LOF"):
        pos=name.find(marker)
        if pos>=0:
            return name[:pos+len(marker)],"NAME_PROXY_NOT_VERIFIED_SAME_INDEX"
    return name or str(row.get("code") or ""),"NAME_PROXY_NOT_VERIFIED_SAME_INDEX"


def add_research_price_features(row, verified_bars):
    """Add research-only fields after the producer has certified its suffix.

    This function will not independently certify arbitrary provider history:
    callers must already have assigned CONFIRMED or CONFIRMED_PRICE_ONLY proof.
    It rechecks identity/end/count/prev-close and never adds current/future bars
    to the completed history. Current observations are separate.
    """
    proof=row.get("_pit_completed_features") or {}
    if proof.get("status") not in {"CONFIRMED","CONFIRMED_PRICE_ONLY"}:
        return {}
    bars=list(verified_bars or [])
    if len(bars)<MIN_HIGHLIGHTS_HISTORY or len(bars)!=proof.get("sample_count"):
        return {}
    dates=[str(b.get("date") or "") for b in bars]
    if len(set(dates))!=len(dates) or dates!=sorted(dates) or dates[-1]!=proof.get("end_date"):
        return {}
    closes=[_pos(b.get("close")) for b in bars]
    prev=_pos(row.get("prev_close"))
    if None in closes or prev is None or not math.isclose(closes[-1],prev,rel_tol=0,abs_tol=1e-6):
        return {}
    if proof.get("status")=="CONFIRMED" and (
            not proof.get("provider") or {b.get("_provider") for b in bars}!={proof["provider"]}):
        return {}
    quote=row.get("_discovery_quote_time") or {}
    at=_stamp(quote.get("effective_market_time_beijing"))
    eligible=quote.get("status")=="DIRECTIONAL_ELIGIBLE" and at is not None and at.astimezone(BEIJING).date().isoformat()>dates[-1]
    price=_pos(row.get("price")) if eligible else None
    seq=closes+([price] if price is not None else [])
    x={"history_through":dates[-1],"sample_count":len(closes),"feature_status":proof["status"],
       "current_observation_eligible":bool(price),"current_price":price,"current_effective_time":quote.get("effective_market_time_beijing") if price else None,
       "completed_return_5d_pct":_qreturn(closes,5),"completed_return_10d_pct":_qreturn(closes,10),
       "completed_return_20d_pct":_qreturn(closes,20),"completed_return_60d_pct":_qreturn(closes,60),
       "current_return_5d_pct":_qreturn(seq,5) if price is not None else None,
       "current_return_10d_pct":_qreturn(seq,10) if price is not None else None,
       "previous_5d_return_pct":_qreturn(seq[:-5],5) if price is not None and len(seq)>10 else None,
       "previous_10d_return_pct":_qreturn(seq[:-10],10) if price is not None and len(seq)>20 else None,
       "current_return_1d_pct":_pct(price,prev) if price is not None else None,
       "prior_5d_range_vs_preceding_20d":_n(proof.get("prior_5d_range_vs_preceding_20d")),
       "prior_5d_low":_pos(proof.get("prior_5d_low")),"prior_5d_high":_pos(proof.get("prior_5d_high")),
       "prior_session_high":_pos(proof.get("prior_session_high")),
       "volume_amount_scope":"completed provider history only; price bridge is not a volume/amount proof"}
    for n in (20,60):
        if len(closes)>=n:
            highs=[_pos(b.get("high")) for b in bars[-n:]]
            high=max(highs) if None not in highs else max(closes[-n:])
            x[f"prior_{n}d_peak"]=high
            x[f"prior_{n}d_peak_basis"]="HISTORICAL_HIGH" if None not in highs else "HISTORICAL_CLOSE_ONLY"
            x[f"drawdown_{n}d_pct"]=_pct(price,high) if price is not None else None
    # Completed OHLC windows only. Each anchor has an actual subsequent
    # 5/10-session sequence that ended before this observation. P75 is a
    # descriptive past range, NOT an expected return/target or price risk gate.
    windows={}
    for n in (5,10):
        favorable=[];adverse=[]
        for i in range(len(bars)-n):
            segment=bars[i+1:i+n+1]
            highs=[_pos(b.get("high")) for b in segment]
            lows=[_pos(b.get("low")) for b in segment]
            cs=closes[i+1:i+n+1]
            if None in highs or None in lows or any(not lo<=c<=hi for lo,c,hi in zip(lows,cs,highs)):
                continue
            anchor=closes[i]
            favorable.append(max(0,(max(highs)/anchor-1)*100))
            adverse.append(max(0,(1-min(lows)/anchor)*100))
        def p75(values):
            return round(sorted(values)[math.ceil(len(values)*.75)-1],6) if values else None
        windows["T+"+str(n)]={"status":"OBSERVED_COMPLETED_OHLC_WINDOWS" if favorable else "UNAVAILABLE_COMPLETE_OHLC",
                      "sample_count":len(favorable),"possible_window_count":max(0,len(bars)-n),
                      "p75_favorable_pct":p75(favorable),"p75_adverse_pct":p75(adverse),
                      "scope":"past completed windows only; favorable/adverse magnitude from anchor close, not target/prediction"}
    x["historical_price_space"]=windows
    if len(closes)>=21:
        changes=[math.log(b/a)*100 for a,b in zip(closes[-21:-1],closes[-20:])]
        mean=sum(changes)/len(changes)
        x["completed_20d_daily_volatility_pct"]=round(math.sqrt(sum((v-mean)**2 for v in changes)/len(changes)),6)
    if price is not None:
        low,high,opening=(_pos(row.get(k)) for k in ("low","high","open"))
        if None not in (low,high,opening) and low<=min(price,opening)<=max(price,opening)<=high:
            x.update(current_open=opening,current_high=high,current_low=low)
            if high>low:
                x["current_range_position"]=round((price-low)/(high-low),6)
        x["distance_to_prior_5d_low_pct"]=_pct(price,x["prior_5d_low"])
        x["distance_to_prior_5d_high_pct"]=_pct(price,x["prior_5d_high"])
    # Cumulative observed CNY compared with full historical sessions, not a
    # fabricated time-of-day baseline. A partial session can genuinely reach
    # a full-session baseline; below is not an adverse conclusion.
    amount=_pos(row.get("amount"));volume=_pos(row.get("volume"))
    verified=row.get("_verified_spot_row") or {}
    source=row.get("broad_quote_source")
    amount_ok=(verified.get("amount_unit")=="CNY" and _n(verified.get("amount"))==amount if verified else source in {"TENCENT_QQ","EASTMONEY_PUSH2"})
    volume_ok=(verified.get("volume_unit")=="share" and _n(verified.get("volume"))==volume if verified else source=="TENCENT_QQ")
    vt=proof.get("volume_amount_trend") or {}
    for key,value,unit_ok in (("amount",amount,amount_ok),("volume",volume,volume_ok)):
        hist=vt.get(key) or {}
        if (price is None or proof["status"]!="CONFIRMED" or not unit_ok or value is None
                or hist.get("status")!="CONFIRMED" or (key=="volume" and proof.get("provider") not in {
                    "hithink_finance_history","tencent_qq_verified_close_reference"})):
            continue
        a,b=_pos(hist.get("recent_5_avg")),_pos(hist.get("baseline_20_avg"))
        if a and b:
            x[f"current_{key}_vs_completed_5d_mean"]=round(value/a,6)
            x[f"current_{key}_vs_completed_20d_mean"]=round(value/b,6)
            x[f"prior_{key}_trend"]=hist.get("trend")
    return {"research_features":x}


def _theme_keys(row):
    result={}
    for v in row.get("_research_theme_keys") or []:
        if isinstance(v,dict) and v.get("family") and v.get("source"):
            result[str(v["family"])]=str(v.get("basis") or "SOURCE_BACKED_THEME_MAPPING")
    # Supplemental name-family hints span different proxy exposures.
    # These are not an exhaustive industry taxonomy nor an eligibility list.
    name=str(row.get("name") or "")
    for key,markers in (
        ("DIGITAL_INFRASTRUCTURE",("人工智能","算力","云计算","数据中心","大数据","通信","软件","信创","信息安全")),
        ("SEMICONDUCTOR_CHAIN",("半导体","芯片","集成电路")),
        ("INDUSTRIAL_EQUIPMENT",("机器人","工业母机","机械","高端制造","自动化")),
        ("ENERGY_TRANSITION",("光伏","储能","电池","新能源","风电","电网")),
        ("HEALTHCARE",("医疗","创新药","医药","生物科技")),
        ("DIVIDEND_CASHFLOW",("红利","股息","现金流")),
        ("CONSUMPTION",("消费","食品饮料","旅游","家电","白酒")),
    ):
        if any(v in name for v in markers):
            result.setdefault(key,"NAME_THEME_PROXY_NOT_OFFICIAL_EXPOSURE")
    return result


def _group_median(objs,key):
    groups=defaultdict(list)
    for obj in objs:
        value=_n(obj["features"].get(key))
        if value is not None:
            groups[obj["exposure_key"]].append(value)
    values=[median(v) for v in groups.values()]
    return (median(values),len(values)) if len(values)>=2 else (None,len(values))


def _external(row, features):
    cutoff=_stamp(features.get("current_effective_time"))
    if cutoff is None:
        return []
    usable=[]
    for driver in row.get("_external_driver_triggers") or []:
        if not isinstance(driver,dict) or not driver.get("asset"):
            continue
        collect=_stamp(driver.get("as_of_collection_utc"))
        provider=_stamp(driver.get("provider_timestamp"))
        # The existing producer mapped this asset; require actual receipt
        # before the ETF quote cutoff, and no future provider timestamp.
        if collect is None or collect>cutoff or cutoff-collect>timedelta(hours=24) or provider is not None and provider>cutoff:
            continue
        if driver.get("direction") not in {"SUPPORTIVE","NEGATIVE","NEUTRAL"}:
            continue
        usable.append({k:driver.get(k) for k in ("asset","family","direction","crowding","provider_timestamp",
                       "provider_timestamp_status","as_of_collection_utc","decision_effect")})
    return usable


def _add(obj,name,stage,evidence,horizons=HORIZONS):
    obj["paths"].append({"path":name,"stage":stage,"evidence":evidence,
                         "hypothesis":PATH_HYPOTHESES[name],"horizons":list(horizons)})


def _independent_paths(obj,row,market_date,broad,theme_stats):
    x=obj["features"];r5=_n(x.get("current_return_5d_pct"))
    p5=_n(x.get("previous_5d_return_pct"));r20=_n(x.get("completed_return_20d_pct"));r60=_n(x.get("completed_return_60d_pct"))
    dd20=_n(x.get("drawdown_20d_pct"));dd60=_n(x.get("drawdown_60d_pct"))
    daily=_n(x.get("current_return_1d_pct"));compression=_n(x.get("prior_5d_range_vs_preceding_20d"))
    price=_pos(x.get("current_price"));low=_pos(x.get("prior_5d_low"));high=_pos(x.get("prior_5d_high"))
    today_low=_pos(x.get("current_low"));position=_n(x.get("current_range_position"))
    feedback="RECOVERING" if (daily is not None and daily>0) or (r5 is not None and p5 is not None and r5>p5) else "NOT_YET_CONFIRMED"
    acceleration=r5-p5 if r5 is not None and p5 is not None else None
    relative= r5-broad["current_5d_median_pct"] if r5 is not None and broad["current_5d_median_pct"] is not None else None
    previous_relative=p5-broad["previous_5d_median_pct"] if p5 is not None and broad["previous_5d_median_pct"] is not None else None
    rel_change=relative-previous_relative if relative is not None and previous_relative is not None else None
    broken=bool(today_low is not None and low is not None and today_low<low)
    released=bool(price is not None and high is not None and price>=high)
    amount5=_n(x.get("current_amount_vs_completed_5d_mean"));amount20=_n(x.get("current_amount_vs_completed_20d_mean"))
    x.update(relative_current_5d_pct=relative,relative_previous_5d_pct=previous_relative,return_acceleration_5d_pp=acceleration,
             relative_strength_change_pp=rel_change,prior_5d_low_broken=broken if today_low is not None and low is not None else None)
    completed5=_n(x.get("completed_return_5d_pct"))
    if completed5 is not None and completed5<0 and r20 is not None and r20<0:
        _add(obj,"DEEP_ADJUSTMENT_REVERSAL","RESPONSE" if feedback=="RECOVERING" else "SETUP",
             {"completed_return_5d_pct":completed5,"completed_return_20d_pct":r20,"completed_return_60d_pct":r60,"drawdown_20d_pct":dd20,
              "drawdown_60d_pct":dd60,"feedback":feedback,"prior_5d_low_broken":x["prior_5d_low_broken"]})
    if compression is not None and compression<=.85:
        _add(obj,"COMPRESSION_RELEASE","RESPONSE" if released else "SETUP",
             {"normalized_range_ratio":compression,"price_breaks_prior_5d_high":released if high else None,
              "prior_5d_low_broken":x["prior_5d_low_broken"]})
    if acceleration is not None and acceleration>=2 and (r20 is not None and r20>0 or r5>0):
        _add(obj,"RETURN_ACCELERATION","RESPONSE" if r5>0 else "SETUP",
             {"current_5d_pct":r5,"prior_5d_pct":p5,"acceleration_pp":acceleration})
    if rel_change is not None and rel_change>=1 and relative>=-1 and previous_relative<=0:
        _add(obj,"RELATIVE_STRENGTH_SWITCH","RESPONSE" if relative>=0 else "SETUP",
             {"current_relative_pct":relative,"previous_relative_pct":previous_relative,"relative_change_pp":rel_change,
              "reference":"INDEPENDENT_EXPOSURE_MEDIAN_NOT_WHOLE_MARKET"})
    r20_median=broad.get("completed_20d_median_pct")
    relative20=r20-r20_median if r20 is not None and r20_median is not None else None
    x["relative_completed_20d_pct"]=relative20
    if r20 is not None and (relative20>0 if relative20 is not None else r20>0):
        if r5 is not None and r5>0:
            _add(obj,"TREND_CONTINUATION","RESPONSE",
                 {"completed_20d_pct":r20,"relative_completed_20d_pct":relative20,"completed_60d_pct":r60,"current_5d_pct":r5,"current_day_pct":daily})
        if (r5 is not None and r5<=0 or daily is not None and daily<0):
            _add(obj,"TREND_PULLBACK","RESPONSE" if position is not None and position>=.6 else "SETUP",
                 {"completed_20d_pct":r20,"relative_completed_20d_pct":relative20,"completed_60d_pct":r60,"current_5d_pct":r5,"current_day_pct":daily,
                  "prior_5d_low_broken":x["prior_5d_low_broken"],"current_range_position":position})
    short_structure=None
    sample_count=x.get("sample_count",0)
    if isinstance(sample_count,int) and 6<=sample_count<25 and r5 is not None and price and high and low:
        short_completed=_n(x.get("completed_return_5d_pct"))
        if released and short_completed is not None and short_completed>0:
            short_structure="BREAKOUT"
        elif r5<=-4 and _pct(price,high)<=-5:
            short_structure="MATERIAL_SHORT_ADJUSTMENT"
        elif short_completed is not None and short_completed>0 and daily is not None and daily<0 and today_low is not None and today_low>=low:
            short_structure="SHORT_TREND_PULLBACK"
        if short_structure:
            _add(obj,"SHORT_HISTORY_STRUCTURE","RESPONSE" if short_structure=="BREAKOUT" else "SETUP",
                 {"actual_completed_session_count":sample_count,"structure":short_structure,"completed_5d_pct":short_completed,
                  "current_5d_pct":r5,"prior_5d_high":high,"prior_5d_low":low,
                  "scope":"short verified price context only; unobserved medium/long history remains unknown"})
    independent_price=bool(obj["paths"] or price is not None and high is not None and price>=high)
    if amount5 is not None and amount20 is not None and amount5>=1 and amount20>=1 and independent_price:
        _add(obj,"PARTICIPATION_RECOVERY","RESPONSE",{"amount_vs_completed_5d_mean":amount5,
             "amount_vs_completed_20d_mean":amount20,"volume_vs_completed_5d_mean":x.get("current_volume_vs_completed_5d_mean"),
             "volume_vs_completed_20d_mean":x.get("current_volume_vs_completed_20d_mean"),
             "prior_amount_trend":x.get("prior_amount_trend"),"prior_volume_trend":x.get("prior_volume_trend"),
             "scope":"observed cumulative money vs completed baselines, not extrapolated current full day"})
    if relative is not None and rel_change is not None and relative>=-1 and rel_change>0:
        groups=[{"theme":key,**theme_stats[key],"mapping_basis":basis} for key,basis in obj["theme_keys"].items()
                if key in theme_stats and theme_stats[key]["distinct_exposures"]>=2 and theme_stats[key]["improving_exposures"]>=2]
        if groups:
            _add(obj,"THEME_ROTATION_DIFFUSION","RESPONSE" if relative>=0 else "SETUP",{"themes":groups,
                 "relative_change_pp":rel_change,"current_relative_pct":relative})
    drivers=[] if obj.get("local_price_only") else _external(row,x)
    if drivers:
        x["external_driver_evidence"]=drivers
        if independent_price and any(d["direction"]=="SUPPORTIVE" for d in drivers):
            _add(obj,"EXTERNAL_DRIVER","SETUP",{"drivers":drivers,"scope":"mapped external evidence not standalone ETF price proof"})
    x["signature"]={
        "trend_20":_sign(r20),"trend_60":_sign(r60),"short_trend":_sign(r5),
        "return20_band":_band(r20,[-10,-5,0,5,10],["LE_NEG10","NEG10_NEG5","NEG5_ZERO","ZERO_5","5_10","GT10"]),
        "return5_band":_band(completed5,[-5,-2,0,2,5],["LE_NEG5","NEG5_NEG2","NEG2_ZERO","ZERO_2","2_5","GT5"]),
        "historical_room_5_band":_band(_n(((x.get("historical_price_space") or {}).get("T+5") or {}).get("p75_favorable_pct")),[2,5,10],["LE2","2_5","5_10","GT10"]),
        "historical_room_10_band":_band(_n(((x.get("historical_price_space") or {}).get("T+10") or {}).get("p75_favorable_pct")),[2,5,10],["LE2","2_5","5_10","GT10"]),
        "drawdown_20":_band(dd20,[-15,-8,-3],["DEEP","ADJUSTED","PULLBACK","NEAR_HIGH"]),
        "drawdown_60":_band(dd60,[-20,-12,-5],["DEEP","ADJUSTED","PULLBACK","NEAR_HIGH"]),
        "compression":_band(compression,[.6,.75,1],["STRONG","COMPRESSED","NORMAL","EXPANDED"]),
        "release":"BREAKOUT" if released else "NO_BREAKOUT" if price and high else None,
        "acceleration":_band(acceleration,[0,2,5],["NEGATIVE","SMALL","IMPROVING","STRONG"]),
        "relative":_sign(relative),"relative_switch":"CROSSED" if relative is not None and relative>=0 and previous_relative is not None and previous_relative<=0 else "IMPROVING" if rel_change is not None and rel_change>0 else "NO_SWITCH" if rel_change is not None else None,
        "participation":"BASELINE_REACHED" if amount5 is not None and amount20 is not None and amount5>=1 and amount20>=1 else "NOT_REACHED_AT_OBSERVATION" if amount5 is not None and amount20 is not None else None,
        "short_structure":short_structure,"response":feedback,"prior_low":"BROKEN" if broken else "HELD" if today_low and low else None,
    }


_SIGNATURE_KEYS={
    "DEEP_ADJUSTMENT_REVERSAL":("drawdown_20","drawdown_60","short_trend"),
    "COMPRESSION_RELEASE":("compression","release","trend_20"),
    "RETURN_ACCELERATION":("acceleration","short_trend","trend_20"),
    "RELATIVE_STRENGTH_SWITCH":("relative_switch","short_trend","trend_20"),
    "TREND_CONTINUATION":("trend_20","trend_60","short_trend"),
    "TREND_PULLBACK":("trend_20","short_trend","drawdown_20"),
    "PARTICIPATION_RECOVERY":("participation","trend_20","short_trend"),
    "THEME_ROTATION_DIFFUSION":("relative","relative_switch","trend_20"),
    "EXTERNAL_DRIVER":("short_trend","trend_20","response"),
    "SHORT_HISTORY_STRUCTURE":("short_trend","short_structure","response"),
}


def _horizon(v):
    return "T+"+str(v) if str(v) in {"5","10"} else str(v)


def _path_names(items):
    return {str(p.get("path")) if isinstance(p,dict) else str(p) for p in items or []}


def _build_sample_index(samples,market_date):
    index=defaultdict(list)
    for item in samples or []:
        if not isinstance(item,dict) or item.get("validated") is not True or not item.get("anchor_market_date") or not item.get("target_market_date"):
            continue
        if not str(item["anchor_market_date"])<str(item["target_market_date"])<market_date:
            continue
        h=_horizon(item.get("horizon"));features=item.get("features") or {}
        signature=features.get("signature") or {}
        if h not in HORIZONS or not isinstance(signature,dict) or _n(item.get("endpoint_return_pct")) is None:
            continue
        for path in _path_names(item.get("paths")):
            pf=(item.get("path_features") or {}).get(path) or features
            path_signature=pf.get("signature") or signature
            keys=_SIGNATURE_KEYS.get(path,())
            matched=tuple((k,path_signature[k]) for k in keys if path_signature.get(k) is not None)
            if len(matched)<2:
                continue
            index[path,h,matched].append(item)
    return index


def _similarity(path,h,signature,index,memo=None):
    keys=_SIGNATURE_KEYS[path]
    matched=tuple((k,signature[k]) for k in keys if signature.get(k) is not None)
    memo_key=(path,h,matched)
    if memo is not None and memo_key in memo:
        return memo[memo_key]
    values=index.get(memo_key,[]) if len(matched)>=2 else []
    # Same anchor/exposure observations represent one sample, not many fund
    # names following one index. Use median for explicit tie dedup grouping.
    groups=defaultdict(list)
    for x in values:
        groups[(str(x["anchor_market_date"]),str(x.get("exposure_key") or x.get("code") or ""))].append(x)
    if not groups:
        result={"status":"UNKNOWN_NO_MATURE_COMPARABLE_SAMPLE","signature":dict(matched),"sample_count":0,"sample_days":0}
        if memo is not None:memo[memo_key]=result
        return result
    endpoints=[median(_n(x["endpoint_return_pct"]) for x in v) for v in groups.values()]
    def med(field):
        vals=[median(z) for v in groups.values() if (z:=[y for x in v if (y:=_n(x.get(field))) is not None])]
        return round(median(vals),4) if vals else None
    hit_groups=[v for v in groups.values() if any(isinstance(x.get("winner"),bool) for x in v)]
    hits=sum(1 for v in hit_groups if sum(x.get("winner") is True for x in v)>=len(v)/2)
    result={"status":"OBSERVED_HISTORICAL_RESEARCH_NOT_PROBABILITY","signature":dict(matched),
            "sample_count":len(groups),"sample_days":len({k[0] for k in groups}),"winner_evidence_count":len(hit_groups),
            "winner_hits":hits,"median_endpoint_return_pct":round(median(endpoints),4),"median_relative_return_pct":med("relative_return_pct"),
            "median_mfe_pct":med("mfe_pct"),"median_mae_pct":med("mae_pct"),
            "scope":"mature anchor/exposure-deduplicated observed cohort; small samples are research evidence only"}
    if memo is not None:memo[memo_key]=result
    return result


# Fixed combinations are research bins, not qualification constraints.
# They are shared across dates, so analog discovery cannot invent an ad hoc
# signature from a later winner. Every matched combination is disclosed.
_ANALOG_COMBINATIONS={
    "TREND20_COMPLETED5":("return20_band","return5_band"),
    "TREND20_SHORT_DIRECTION":("trend_20","short_trend"),
    "RELATIVE_SWITCH_TREND":("relative_switch","relative","trend_20"),
    "PARTICIPATION_TREND":("participation","trend_20","short_trend"),
}


def _analog_combinations(h):
    return {**_ANALOG_COMBINATIONS,"COMPRESSION_HISTORICAL_ROOM":("compression","historical_room_5_band" if h=="T+5" else "historical_room_10_band")}


def _objective_label(sample, name):
    if name == "positive_endpoint":
        value = _n(sample.get("endpoint_return_pct"))
        return None if value is None else value > 0
    if name == "relative_leader":
        value = sample.get("relative_leader")
        return value if isinstance(value, bool) else None
    mfe, mae = _n(sample.get("mfe_pct")), _n(sample.get("mae_pct"))
    return None if mfe is None or mae is None else max(0, mfe) > max(0, -mae)


def _build_analog_index(samples,market_date):
    index=defaultdict(list);baselines=defaultdict(dict)
    # Samples already chosen by anchor-known exposure representation in the
    # archive. Dedup here defensively; no future outcome chooses a proxy.
    prior={}
    for item in samples or []:
        if not isinstance(item,dict) or not item.get("anchor_market_date") or not item.get("target_market_date"):
            continue
        h=_horizon(item.get("horizon"));d=str(item["anchor_market_date"])
        if h not in HORIZONS or not d<str(item["target_market_date"])<market_date or not isinstance(item.get("winner"),bool) or _n(item.get("endpoint_return_pct")) is None:
            continue
        exposure=str(item.get("exposure_key") or item.get("code") or "")
        if not exposure:
            continue
        key=(h,d,exposure)
        # Incoming archive can legally contain one proxy per anchor/exposure;
        # if duplicate, choose by known anchor amount then deterministic code.
        amount=_n(item.get("anchor_amount"))
        rank=(-(amount or 0),str(item.get("code") or ""))
        if key not in prior or rank<prior[key][0]:
            prior[key]=(rank,item)
    for (h,day,exposure),(_,item) in prior.items():
        baselines[h][(day,exposure)]=item["winner"]
        f=item.get("features") or {};sig=f.get("signature") or {}
        if item.get("validated") is not True or not isinstance(sig,dict):
            continue
        for label,keys in _analog_combinations(h).items():
            values=tuple((k,sig.get(k)) for k in keys)
            if all(v is not None for _,v in values):
                index[h,label,values].append(item)
    base={h:{"observed":len(v),"hits":sum(v.values()),"hit_rate":sum(v.values())/len(v),
             "sample_days":len({k[0] for k in v})} for h,v in baselines.items() if v}
    for h, b in base.items():
        rows = [item for (hh, _, _), (_, item) in prior.items() if hh == h]
        b["objective_rates"] = {}
        for name in ("positive_endpoint", "relative_leader", "favorable_excursion"):
            labels = [_objective_label(x, name) for x in rows]
            known = [v for v in labels if isinstance(v, bool)]
            b["objective_rates"][name] = sum(known)/len(known) if known else None
    return index,base


def _analog_for_object(obj,index,baselines,memo=None):
    signature=obj["features"].get("signature") or {}
    result={};positive_horizons=[]
    for h in HORIZONS:
        base=baselines.get(h)
        matches=[]
        if base:
            for label,keys in _analog_combinations(h).items():
                values=tuple((k,signature.get(k)) for k in keys)
                if not all(v is not None for _,v in values):
                    continue
                memo_key=(h,label,values)
                if memo is not None and memo_key in memo:
                    cached=memo[memo_key]
                    if cached:matches.append(cached)
                    continue
                comparable=index.get(memo_key,[])
                if not comparable:
                    if memo is not None:memo[memo_key]=None
                    continue
                n=len(comparable);hits=sum(v["winner"] for v in comparable);days=len({v["anchor_market_date"] for v in comparable})
                def med(key):
                    v=[v for x in comparable if (v:=_n(x.get(key))) is not None]
                    return round(median(v),6) if v else None
                endpoint=med("endpoint_return_pct");relative=med("relative_return_pct")
                rate=hits/n;edge=rate-base["hit_rate"]
                # Preserve separate explanations: relative leadership can be
                # informative in a falling market, without claiming a profit.
                objective_edges = {}
                for label_key in ("positive_endpoint", "relative_leader", "favorable_excursion"):
                    labels = [_objective_label(x, label_key) for x in comparable]
                    known = [v for v in labels if isinstance(v, bool)]
                    baseline = (base.get("objective_rates") or {}).get(label_key)
                    objective_edges[label_key] = (round(sum(known)/len(known)-baseline, 6)
                                                  if known and baseline is not None else None)
                positive = any(v is not None and v > 0 for v in objective_edges.values())
                maturity="MATURE" if n>=MIN_MATURE_PATH_OBSERVATIONS and days>=MIN_MATURE_PATH_DAYS else "LIMITED"
                match={"signature_name":label,"signature":dict(values),"observed":n,"hits":hits,"sample_days":days,
                                "hit_rate":round(rate,6),"base_rate":round(base["hit_rate"],6),"hit_rate_edge":round(edge,6),
                                "median_endpoint_return_pct":endpoint,"median_relative_return_pct":relative,
                                "median_mfe_pct":med("mfe_pct"),"median_mae_pct":med("mae_pct"),
                                "maturity":maturity,"objective_edges":objective_edges,"positive_observed_edge":positive}
                if memo is not None:memo[memo_key]=match
                matches.append(match)
        supported=[m for m in matches if m["positive_observed_edge"]]
        # Fixed combination order is the primary receipt, not the best
        # observed return picked after looking at many feature bins.
        result[h]={"status":"POSITIVE_OBSERVED_EDGE_RESEARCH_ONLY" if supported else
                    "MATCHED_WITHOUT_POSITIVE_EDGE" if matches else "UNKNOWN_NO_MATURE_COMPARABLE_SAMPLE",
                   "base":base,"matches":matches,"primary_support":supported[0] if supported else None,
                   "scope":"observed cohort frequency and price excursions, not a forecast probability"}
        if supported:positive_horizons.append(h)
    obj["historical_analog_evidence"]=result
    if positive_horizons:
        _add(obj,"HISTORICAL_ANALOG","SETUP",{"direction":"INDEPENDENT_HISTORICAL_FEATURE_MATCH",
                "supported_horizons":positive_horizons,"historical_evidence":result},positive_horizons)
    return result


def _path_learning(path,h,feedback):
    s=((feedback or {}).get(path) or {}).get(h) or {}
    n,k,days=s.get("observed"),s.get("hits"),s.get("sample_days")
    if not isinstance(days,int) and isinstance(s.get("dates"),list):
        days=len(set(s["dates"]))
    base=_n(s.get("base_rate")) if s.get("base_rate") is not None else _n(s.get("base_hit_rate"))
    if base is not None and not 0<=base<=1:base=None
    if not all(isinstance(v,int) and not isinstance(v,bool) for v in (n,k)) or n<=0 or not 0<=k<=n:
        return {"status":"UNKNOWN_NO_MATURE_PATH_OUTCOMES","observed":0,"hits":0,"sample_days":0,"hit_rate":None}
    # If historical path owner does not provide sample days, don't claim
    # independent temporal maturity and don't give permanent preference.
    sufficient=n>=MIN_MATURE_PATH_OBSERVATIONS and isinstance(days,int) and days>=MIN_MATURE_PATH_DAYS
    return {"status":"MATURE_PATH_EVIDENCE" if sufficient else "LIMITED_PATH_EVIDENCE", "observed":n,"hits":k,
            "sample_days":days if isinstance(days,int) else None,"hit_rate":round(k/n,6),"base_rate":base,
            "objectives": s.get("objectives") or {},
            "evaluation_basis":s.get("evaluation_basis"),"all_matched_path_observed":s.get("all_matched_path_observed"),
            "all_matched_path_hits":s.get("all_matched_path_hits"),
            "mean_relative_return_pct":_n(s.get("mean_relative_return_pct")),
            "mean_favorable_pct":_n(s.get("mean_favorable_pct")),
            "mean_adverse_pct":_n(s.get("mean_adverse_pct")),
            "base_mean_favorable_pct":_n(s.get("base_mean_favorable_pct")),
            "scope":"historical observed frequency, not a forecast probability"}


def _stable_rotation(values,seed):
    if not values:
        return []
    result=sorted(values,key=lambda v:hashlib.sha256(f"{seed}|{v}".encode()).hexdigest())
    return result


def _interleave(a,b):
    out=[]
    for i in range(max(len(a),len(b))):
        if i<len(a):out.append(a[i])
        if i<len(b):out.append(b[i])
    return out


def _path_metric(path,obj,h):
    """One transparent path-specific evidence comparator (not a buy score)."""
    x=obj["features"]
    space=(x.get("historical_price_space") or {}).get(h) or {}
    p=next(v for v in obj["paths"] if v["path"]==path)
    evidence=p.get("evidence") or {}
    if path=="DEEP_ADJUSTMENT_REVERSAL":
        value=_n(x.get("completed_return_20d_pct"))
        return "COMPLETED_20D_DEEPER_ADJUSTMENT", (None if value is None else -value,)
    if path=="COMPRESSION_RELEASE":
        ratio=_n(x.get("prior_5d_range_vs_preceding_20d"))
        return "HISTORICAL_FAVORABLE_P75_THEN_TIGHTNESS",(_n(space.get("p75_favorable_pct")),None if ratio is None else -ratio)
    if path=="RETURN_ACCELERATION":
        return "NONOVERLAPPING_5D_RETURN_ACCELERATION_PP",(_n(x.get("return_acceleration_5d_pp")),)
    if path=="RELATIVE_STRENGTH_SWITCH":
        return "RELATIVE_5D_CHANGE_PP",(_n(x.get("relative_strength_change_pp")),)
    if path in {"TREND_CONTINUATION","TREND_PULLBACK"}:
        relative=_n(x.get("relative_completed_20d_pct"))
        return "COMPLETED_20D_RELATIVE_RETURN", (relative,_n(x.get("completed_return_20d_pct")) if relative is None else None)
    if path=="PARTICIPATION_RECOVERY":
        return "OBSERVED_AMOUNT_20D_RATIO_THEN_VOLUME_20D_RATIO",(_n(x.get("current_amount_vs_completed_20d_mean")),_n(x.get("current_volume_vs_completed_20d_mean")))
    if path=="THEME_ROTATION_DIFFUSION":
        groups=evidence.get("themes") or []
        breadth=max((g["improving_exposures"]/g["distinct_exposures"] for g in groups if g.get("distinct_exposures")),default=None)
        return "INDEPENDENT_EXPOSURE_THEME_IMPROVEMENT_BREADTH", (breadth,_n(x.get("relative_strength_change_pp")))
    if path=="HISTORICAL_ANALOG":
        support=((obj.get("historical_analog_evidence") or {}).get(h) or {}).get("primary_support") or {}
        return "OBSERVED_MATCHED_SIGNATURE_HIT_RATE_EDGE",(_n(support.get("hit_rate_edge")),_n(support.get("observed")))
    if path=="EXTERNAL_DRIVER":
        return "OBJECT_RELATIVE_CHANGE_WITH_PIT_MAPPED_DRIVER",(_n(x.get("relative_strength_change_pp")),_n(x.get("current_return_5d_pct")))
    return "OBSERVED_HISTORICAL_SHORT_PRICE_SPACE",(_n(space.get("p75_favorable_pct")),_n(x.get("current_return_5d_pct")))


def _path_order(path,obj,h,seed):
    label,metrics=_path_metric(path,obj,h)
    # Missing proof is not fabricated as zero; use only a secondary factual
    # comparator when provided. Hash breaks exact comparison equivalence.
    return tuple((v is None,0 if v is None else -v) for v in metrics)+(hashlib.sha256(f"{seed}|{h}|{path}|{obj['code']}".encode()).hexdigest(),)


def build_active_return_discovery(rows, *, market_date, path_feedback=None, historical_samples=None,
                                  pulse_slot=None, max_highlights=24):
    """Scan every passed identity, then bound only the highlights.

    Existing quote and PIT proof ownership remains with producers. Return
    objects even when evidence is unavailable; never manufacture a zero
    opportunity or assign actions from a research result.
    """
    objects=[];bycode={}
    for row in rows:
        code=str(row.get("code") or "")
        if not code or code in bycode:
            continue
        bycode[code]=row
        proof=row.get("_pit_completed_features") or {}
        f=dict(proof.get("research_features") or {})
        quote=row.get("_discovery_quote_time") or {}
        exposure,basis=_exposure(row)
        legal=(quote.get("status")=="DIRECTIONAL_ELIGIBLE" and
               proof.get("status") in {"CONFIRMED","CONFIRMED_PRICE_ONLY"} and
               bool(f.get("current_observation_eligible")) and f.get("history_through")==proof.get("end_date") and
               str(f.get("history_through") or "")<market_date and
               str(f.get("current_effective_time") or "").startswith(market_date))
        guard=(row.get("_product_evidence_guard") or {}).get("status")
        economic_ok=row.get("_research_economic_eligible") is not False and guard!="CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE"
        local_only=guard=="LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED"
        status=("ECONOMIC_EVIDENCE_RESTRICTED" if not economic_ok else "OBSERVABLE_RESEARCH" if legal else
                "REFERENCE_ONLY" if quote.get("status")!="DIRECTIONAL_ELIGIBLE" else "HISTORY_OR_FEATURES_UNAVAILABLE")
        validation_status=("LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED" if local_only else
             "VERIFIED_PROVIDER_HISTORY" if proof.get("status")=="CONFIRMED" else "VERIFIED_PRICE_ONLY_RESEARCH") if status=="OBSERVABLE_RESEARCH" else status
        objects.append({"code":code,"name":str(row.get("name") or code),"status":status,
                        "validation_status":validation_status,"local_price_only":bool(local_only),
                        "economic_eligible":economic_ok,"economic_reason":row.get("_research_economic_reason") or guard,
                        "exposure_key":exposure,"exposure_key_basis":basis,"theme_keys":_theme_keys(row),
                        "features":f if status=="OBSERVABLE_RESEARCH" else {},
                        "paths":[],"not_highlighted_reason":"NO_RESEARCH_EVIDENCE"})
    legal=[o for o in objects if o["status"]=="OBSERVABLE_RESEARCH"]
    # Relative changes require a matched common exposure/feature cohort;
    # a newly listed product cannot alter one side of the comparator alone.
    comparable=[o for o in legal if not o["local_price_only"]
                and _n(o["features"].get("current_return_5d_pct")) is not None
                and _n(o["features"].get("previous_5d_return_pct")) is not None]
    cm,cn=_group_median(comparable,"current_return_5d_pct");pm,pn=_group_median(comparable,"previous_5d_return_pct")
    m20,n20=_group_median([o for o in legal if not o["local_price_only"]],"completed_return_20d_pct")
    broad={"completed_20d_median_pct":m20,"completed_20d_exposure_count":n20,"current_5d_median_pct":cm,"previous_5d_median_pct":pm,"current_5d_exposure_count":cn,"previous_5d_exposure_count":pn,
           "scope":"available verified price feature exposure medians, not whole-market coverage"}
    # Measure diffusion using *distinct exposure proxies*, not clone counts.
    themes=defaultdict(lambda:defaultdict(list))
    if cm is not None and pm is not None:
        for o in comparable:
            v,p=_n(o["features"].get("current_return_5d_pct")),_n(o["features"].get("previous_5d_return_pct"))
            if v is None or p is None:continue
            for key in o["theme_keys"]:
                themes[key][o["exposure_key"]].append((v-cm)-(p-pm))
    stats={key:{"distinct_exposures":len(ex),"improving_exposures":sum(median(vals)>0 for vals in ex.values()),
                "median_relative_change_pp":round(median([median(vals) for vals in ex.values()]),6),
                "scope":"observed name/source theme exposure proxies"} for key,ex in themes.items()}
    index=_build_sample_index(historical_samples,market_date)
    analog_index,analog_baselines=_build_analog_index(historical_samples,market_date)
    competition={h:{} for h in HORIZONS}
    similarity_memo={};analog_memo={}
    counts={path:0 for path in PATHS};lanes=defaultdict(list)
    for o in legal:
        _independent_paths(o,bycode[o["code"]],market_date,broad if not o["local_price_only"] else {
            "current_5d_median_pct":None,"previous_5d_median_pct":None},stats if not o["local_price_only"] else {})
        if not o["local_price_only"]:
            _analog_for_object(o,analog_index,analog_baselines,analog_memo)
        if o["local_price_only"]:
            # Local ETF price movement is observable; no claim of underlying
            # revaluation or active economic swing follows from premium alone.
            for p in o["paths"]:
                p["evidence"]["local_price_limitation"]="LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED"
        if not o["paths"]:
            o["not_highlighted_reason"]="NO_INDEPENDENT_HYPOTHESIS"
        else:
            o["not_highlighted_reason"]="COMPETING_NOT_DISPLAYED"
        for p in o["paths"]:
            path=p["path"];counts[path]+=1
            p["historical_evidence"]=(o["historical_analog_evidence"] if path=="HISTORICAL_ANALOG" else
                {h:_similarity(path,h,o["features"]["signature"],index,similarity_memo) for h in HORIZONS})
            for h in p["horizons"]:
                lanes[h,path].append(o)
                competition[h][path]=_path_learning(path,h,path_feedback)
    seed=f"{market_date}|{pulse_slot if pulse_slot is not None else ''}"
    alternates={}
    for (h,path),group in lanes.items():
        group.sort(key=lambda o:_path_order(path,o,h,seed))
        by_exposure=defaultdict(list)
        for o in group:
            by_exposure[o["exposure_key"]].append(o["code"])
        for rank,(exp,codes) in enumerate(by_exposure.items(),1):
            alternates[h,path,exp]=codes
            if rank<=6:
                # Record the same path-specific leading exposures which
                # actually compete, not the whole broad matching cohort.
                # This is a research evaluation slice, not an admission cap.
                by_code_object=next(o for o in group if o["code"]==codes[0])
                by_code_object.setdefault("path_frontier",{}).setdefault(h,{})[path]=rank
        lanes[h,path]=deque(group)
    schedules={};bonus_paths={}
    for h in HORIZONS:
        available=list(competition[h])
        matured=[p for p in available if competition[h][p]["status"]=="MATURE_PATH_EVIDENCE"]
        exploration=[p for p in available if p not in matured]
        ordered=_stable_rotation(matured,seed+h)
        ordered.sort(key=lambda p:competition[h][p]["hit_rate"],reverse=True)
        # Exploration lane alternates with observed paths; not permanently
        # excluded even when historical sample/hit rate is absent.
        schedules[h]=_interleave(ordered,_stable_rotation(exploration,seed+h))
        historical_median=median([competition[h][p]["hit_rate"] for p in matured]) if len(matured)>1 else None
        hit_edge=[p for p in ordered if
            (competition[h][p].get("base_rate") is not None and competition[h][p]["hit_rate"]>competition[h][p]["base_rate"])
            or (competition[h][p].get("base_rate") is None and historical_median is not None and competition[h][p]["hit_rate"]>historical_median)]
        # Give separate research resources to leading-hit and relative-return
        # evidence. No risk-adjusted score or trade gate; every path still
        # gets an exploratory turn, and unfavorable excursions stay visible.
        objective_edges = []
        for objective in ("positive_endpoint", "relative_leader", "favorable_excursion"):
            supported = [p for p in available if competition[h][p].get("observed", 0) > 0 and
                         (((competition[h][p].get("objectives") or {}).get(objective) or {}).get("edge") or 0) > 0]
            supported.sort(key=lambda p: competition[h][p]["objectives"][objective]["edge"], reverse=True)
            objective_edges.append(supported)
        relative_edge=sorted([p for p in ordered if
                     (competition[h][p].get("mean_relative_return_pct") or 0)>0],
                     key=lambda p:competition[h][p]["mean_relative_return_pct"],reverse=True)
        bonus_paths[h]=list(dict.fromkeys(
            p for row in zip_longest(*objective_edges, hit_edge, relative_edge)
            for p in row if p is not None
        ))
    highlights=[];priority_order=[];used=set();displayed=set();displayed_exposures=set()
    cap=max(0,int(max_highlights))
    horizon_order=list(HORIZONS)
    if pulse_slot is not None and int(pulse_slot)%2:
        horizon_order.reverse()
    # One first-wave turn for each available path; additional turns for
    # paths with mature positive edge vs real baseline (or the observed
    # mature-path median) only after that exploratory wave.
    rings={h:deque([*schedules[h],*bonus_paths[h]]) for h in HORIZONS}
    while True:
        progressed=False
        for h in horizon_order:
            ring=rings[h]
            for _ in range(len(ring)):
                path=ring.popleft()
                queue=lanes[h,path]
                while queue and queue[0]["exposure_key"] in used:
                    queue.popleft()
                if not queue:
                    continue
                obj=queue.popleft()
                if queue:ring.append(path)
                used.add(obj["exposure_key"])
                primary=next(p for p in obj["paths"] if p["path"]==path)
                comparator,comparison_values=_path_metric(path,obj,h)
                order_item={"code":obj["code"],"name":obj["name"],"exposure_key":obj["exposure_key"],
                     "exposure_key_basis":obj["exposure_key_basis"],"validation_status":obj["validation_status"],
                     "primary_path":path,"path":path,"horizon":h,"path_learning":competition[h][path],
                     "path_comparison_basis":comparator,"path_comparison_values":list(comparison_values),
                     "alternate_proxy_codes":[code for code in alternates[h,path,obj["exposure_key"]] if code!=obj["code"]],
                     "selection_reason":"INDEPENDENT_EXPOSURE_HORIZON_PATH_COMPETITION_WITH_EXPLORATION",
                     "local_price_only":obj["local_price_only"],"economic_reason":obj["economic_reason"]}
                priority_order.append(order_item)
                if len(highlights)<cap:
                    displayed.add(obj["code"]);displayed_exposures.add(obj["exposure_key"])
                    highlights.append({**order_item,"paths":obj["paths"],"primary_evidence":primary,
                        "features":obj["features"],"research_features":obj["features"],"scope":"RESEARCH_HIGHLIGHT_ONLY"})
                progressed=True
                break
        if not progressed:break
    for o in objects:
        if o["code"] in displayed:o["not_highlighted_reason"]=None
        elif o["paths"]:
            o["not_highlighted_reason"]="SAME_EXPOSURE_ALREADY_DISPLAYED" if o["exposure_key"] in displayed_exposures else "DISPLAY_CAP_ONLY"
    return {"status":"RESEARCH_SCAN_COMPLETE_WITH_AVAILABLE_EVIDENCE" if legal else "RESEARCH_EVIDENCE_UNAVAILABLE",
            "market_date":market_date,"objects":objects,"highlights":highlights,"priority_order":priority_order,"path_counts":counts,
            "horizon_path_competition":competition,"horizon_path_schedule":schedules,"horizon_positive_edge_bonus_paths":bonus_paths,"reference_cohort":broad,
            "historical_analog_learning_status":"OBSERVED_MATURE_BASELINES" if analog_baselines else "UNKNOWN_NO_MATURE_TRACE",
            "historical_analog_baselines":analog_baselines,
            "coverage":{"passed_identity_count":len(objects),"observable_research_count":len(legal),
                        "identity_with_path_count":sum(bool(o["paths"]) for o in objects),
                        "highlight_count":len(highlights),"highlight_capacity":cap,
                        "not_observable_count":len(objects)-len(legal),
                        "distinct_highlight_exposures":len(displayed_exposures),"priority_exposure_count":len(priority_order)},
            "scope":"ALL_INPUT_IDENTITIES_SCANNED; HIGHLIGHTS_ONLY_BOUNDED; RESEARCH_NOT_TRADE_AUTHORITY",
            "path_hypotheses":PATH_HYPOTHESES}
