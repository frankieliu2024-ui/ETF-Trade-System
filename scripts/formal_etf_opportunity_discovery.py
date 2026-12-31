from __future__ import annotations

import csv
import hashlib
import html
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone, time as clock_time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from hyperliquid_contribution import build_contribution
from fixed_ratio_position_metrics import risk_quote_evidence
try:
    import discovery_history_maintenance as maintenance
    from discovery_active_return import build_active_return_discovery, add_research_price_features
except ModuleNotFoundError:
    from scripts import discovery_history_maintenance as maintenance
    from scripts.discovery_active_return import build_active_return_discovery, add_research_price_features

BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
SPOT_URL = "https://push2.eastmoney.com/api/qt/clist/get"
HITHINK_ETF_MASTER_URL = "https://fund.10jqka.com.cn/data/Net/info/ETF_rate_desc_0_0_1_9999_0_0_0_jsonp_g.html"
HISTORY_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
ETF_FS = "b:MK0021,b:MK0022,b:MK0023,b:MK0024,b:MK0827"
FIELDS = "f2,f3,f6,f7,f8,f10,f12,f13,f14,f15,f16,f17,f18,f24,f25,f26,f124"
MIN_AMOUNT = 10_000_000.0
MAX_OBSERVATION_INPUTS_PER_FAMILY = 4
MAX_OBSERVATION_CANDIDATES = 12  # legacy unbound replay, not live research capacity
ACTIVE_RETURN_RESEARCH_HIGHLIGHTS = 24  # consumer presentation resource, not scan/eligibility cap
ACTIVE_RETURN_NETWORK_ATTEMPTS = 18  # existing 12+6 range, only for missing provider evidence
MAX_HISTORY_SUCCESS_BUDGET = 12
# Keep opportunity validation capacity independent from read-only holding evidence.
MAX_OPPORTUNITY_HISTORY_SUCCESS_BUDGET = 12
MAX_ACTIVE_EARLY_EXTRA_ATTEMPTS = 6  # distinct evidenced objects, not a reserved quota
# Independent cache acquisition, never counts as a Discovery candidate seat.
# Soft elapsed limits stop launching further batches; a started provider batch
# retains its normal bounded provider timeout. Close can consume backlog faster.
HISTORY_WARMUP_PULSE_ATTEMPTS = 24
HISTORY_WARMUP_CLOSE_ATTEMPTS = 180
HISTORY_WARMUP_PULSE_SECONDS = 20
HISTORY_WARMUP_CLOSE_SECONDS = 120
ACTIVE_EARLY_PATHS = frozenset({"EARLY_FIRST_RECLAIM", "EARLY_COMPRESSION_BREAKOUT", "EARLY_CONTROLLED_PULLBACK", "EARLY_PARTICIPATION_RECOVERY"})
MAX_HISTORY_ATTEMPT_MULTIPLIER = 3
MAX_HISTORY_FETCH_WORKERS = 2
MAX_TENCENT_HYDRATION_WORKERS = 6
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 25
DEFAULT_PROVIDER_RETRY_LIMIT = 2
DEFAULT_SCHEDULED_PROVIDER_MAX_WORKERS = 3
MIN_HISTORY = 65
MIN_BROAD_ETF_UNIVERSE_COUNT = 100
RELATIVE_DIVERGENCE_PCT = 1.5
SHORT_HISTORY_MIN = 20
VOLUME_TREND_MIN_HISTORY = 20
VOLUME_TREND_MIN_VALID_RATIO = 0.8
VOLUME_EXPANSION_RATIO = 1.2


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _runtime_provider_policy() -> dict[str, int]:
    """Read the existing runtime policy; keep safe defaults for isolated callers."""
    policy_path = Path(__file__).resolve().parents[1] / "config" / "runtime_policy.json"
    try:
        payload = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    return {
        "timeout_seconds": max(1, int(payload.get("provider_timeout_seconds", DEFAULT_PROVIDER_TIMEOUT_SECONDS))),
        "retry_limit": max(0, int(payload.get("provider_retry_limit", DEFAULT_PROVIDER_RETRY_LIMIT))),
        "max_workers": max(1, int(payload.get("scheduled_provider_max_workers", DEFAULT_SCHEDULED_PROVIDER_MAX_WORKERS))),
    }


def _request_json(url: str, params: dict[str, Any], timeout: int | None = None) -> dict[str, Any]:
    policy = _runtime_provider_policy()
    request_timeout = timeout if timeout is not None else policy["timeout_seconds"]
    req = Request(
        f"{url}?{urlencode(params)}",
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
    )
    retries = policy["retry_limit"]
    for attempt in range(retries + 1):
        try:
            with urlopen(req, timeout=request_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code not in {408, 425, 429, 500, 502, 503, 504} or attempt >= retries:
                raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt >= retries:
                raise
        time.sleep(min(0.25 * (attempt + 1), 1.0))
    raise RuntimeError("provider retry loop exhausted")


def _spot_row(raw: dict[str, Any]) -> dict[str, Any]:
    code = str(raw.get("f12") or "")
    return {
        "code": code,
        "name": str(raw.get("f14") or code),
        "market_id": int(_num(raw.get("f13")) or (1 if code.startswith("5") else 0)),
        "price": _num(raw.get("f2")),
        "change_pct": _num(raw.get("f3")),
        "amount": _num(raw.get("f6")),
        "amplitude_pct": _num(raw.get("f7")),
        "turnover_pct": _num(raw.get("f8")),
        "volume_ratio": _num(raw.get("f10")),
        "high": _num(raw.get("f15")),
        "low": _num(raw.get("f16")),
        "open": _num(raw.get("f17")),
        "prev_close": _num(raw.get("f18")),
        "return_60d_pct": _num(raw.get("f24")),
        "return_ytd_pct": _num(raw.get("f25")),
        "listing_date": str(raw.get("f26") or ""),
        "provider_timestamp": raw.get("f124"), "broad_quote_source": "EASTMONEY_PUSH2",
    }


def fetch_broad_etf_spot(timeout=None) -> list[dict[str, Any]]:
    def fetch_page(page: int) -> tuple[list[dict[str, Any]], int]:
        parameters = {
            "pn": page, "pz": 100, "po": 0, "np": 1,
            "ut": "bd1d9ddb04089700cf9c27f6f7426281", "fltt": 2, "invt": 2,
            "fid": "f12", "fs": ETF_FS, "fields": FIELDS,
        }
        payload = _request_json(SPOT_URL, parameters, timeout=timeout) if timeout is not None else _request_json(SPOT_URL, parameters)
        data = payload.get("data") or {}
        diff = data.get("diff") or []
        return [_spot_row(x) for x in diff if isinstance(x, dict)], int(data.get("total") or 0)

    first_rows, total = fetch_page(1)
    if not first_rows:
        return []
    # A non-empty but implausibly small cross-section is usually a truncated
    # provider response, not a valid all-market ETF universe.  Accepting it
    # would turn a transport/provider defect into a false low-candidate
    # Discovery (for example, three rows becoming the whole market).  Fail
    # closed so the reconciled source path can use its explicit fallback and
    # preserve the degraded/incomplete distinction.
    if total and total < MIN_BROAD_ETF_UNIVERSE_COUNT:
        raise RuntimeError(
            f"Eastmoney ETF pagination total implausibly small: {total}"
        )
    page_count = max(1, min(50, (total + 99) // 100)) if total else 1
    if page_count == 1:
        return first_rows

    # Pages are independent snapshots of the same broad cross-section. Fetch
    # the remaining pages concurrently, but consume them in page order so
    # provider timing never becomes a hidden ranking signal.
    page_rows: dict[int, list[dict[str, Any]]] = {1: first_rows}
    page_workers = min(_runtime_provider_policy()["max_workers"], page_count - 1)
    with ThreadPoolExecutor(max_workers=page_workers, thread_name_prefix="eastmoney-etf-page") as executor:
        futures = {executor.submit(fetch_page, page): page for page in range(2, page_count + 1)}
        for future in as_completed(futures):
            page = futures[future]
            rows, observed_total = future.result()
            if observed_total and total and observed_total != total:
                raise RuntimeError(f"Eastmoney ETF pagination total changed: first={total} page{page}={observed_total}")
            page_rows[page] = rows
    return [row for page in range(1, page_count + 1) for row in page_rows.get(page, [])]


def _request_json_headers(url: str, params: dict[str, Any], headers: dict[str, str], timeout: int = 12) -> Any:
    req = Request(f"{url}?{urlencode(params)}", headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_hithink_etf_master() -> list[dict[str, Any]]:
    """Enumerate Hithink ETF identities for the secondary resilience path only."""
    req = Request(
        HITHINK_ETF_MASTER_URL,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://fund.10jqka.com.cn/datacenter/jz/kfs/etf/",
            "Accept": "application/json,text/javascript,*/*;q=0.8",
        },
    )
    with urlopen(req, timeout=15) as resp:
        payload_text = resp.read().decode("utf-8", errors="replace").strip()
    if payload_text.startswith("g(") and payload_text.endswith(")"):
        payload_text = payload_text[2:-1]
    elif payload_text.startswith("(") and payload_text.endswith(")"):
        payload_text = payload_text[1:-1]
    payload = json.loads(payload_text)
    raw_rows = ((payload.get("data") or {}).get("data") or {})
    if not isinstance(raw_rows, dict) or not raw_rows:
        raise RuntimeError("Hithink ETF master returned empty or unexpected data")
    result: dict[tuple[int, str], dict[str, Any]] = {}
    for raw in raw_rows.values():
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("code") or "").strip()
        name = str(raw.get("name") or code).strip()
        if not re.fullmatch(r"\d{6}", code):
            continue
        market_id = 1 if code.startswith(("5", "6")) else 0
        result[(market_id, code)] = {
            "code": code,
            "name": name or code,
            "market_id": market_id,
            "exchange": "SSE" if market_id == 1 else "SZSE",
            "identity_source": "HITHINK_ETF_CATEGORY_ENUMERATION",
        }
    if not result:
        raise RuntimeError("Hithink ETF master parsed zero six-digit ETF identities")
    return [result[key] for key in sorted(result)]


def _tencent_spot_row(identity: dict[str, Any], quote: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": identity["code"], "name": str(quote.get("name") or identity.get("name") or identity["code"]),
        "market_id": identity["market_id"], "price": _num(quote.get("last_price")),
        "change_pct": _num(quote.get("price_change_ratio_pct")), "amount": _num(quote.get("turnover")),
        "volume": _num(quote.get("volume")),
        "amplitude_pct": None, "turnover_pct": None, "volume_ratio": None,
        "high": _num(quote.get("high_price")), "low": _num(quote.get("low_price")),
        "open": _num(quote.get("open_price")), "prev_close": _num(quote.get("prev_price")),
        "return_60d_pct": None, "return_ytd_pct": None, "listing_date": "",
        "provider_timestamp": quote.get("provider_timestamp_ms"),
        "provider_symbol": quote.get("provider_symbol"),
        "provider_status_code": quote.get("provider_status_code"),
        "trading_status": quote.get("trading_status"), "tradable": quote.get("tradable"),
        "broad_quote_source": "TENCENT_QQ", "identity_source": identity.get("identity_source"),
    }


def _hydrate_tencent_identities(identities: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Hydrate only the identities that need independent current-market facts."""
    try:
        from scripts.tencent_quote import fetch_tencent_quotes
    except ModuleNotFoundError:
        from tencent_quote import fetch_tencent_quotes

    batches = [
        (offset, identities[offset:offset + 60])
        for offset in range(0, len(identities), 60)
    ]

    def hydrate_batch(offset: int, batch: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
        symbols = [f'{x["code"]}.{"SH" if x["market_id"] == 1 else "SZ"}' for x in batch]
        try:
            quotes = fetch_tencent_quotes(symbols, timeout=10)
        except Exception as exc:
            return offset, [], {"offset": offset, "count": len(batch), "error": str(exc)[-240:]}
        batch_rows = []
        observed = datetime.now(BEIJING).isoformat(timespec="microseconds")
        for identity, symbol in zip(batch, symbols):
            quote = quotes.get(symbol.upper())
            if quote:
                batch_rows.append({**_tencent_spot_row(identity, quote),
                                   "broad_provider_observed_at_beijing": observed})
        return offset, batch_rows, None

    completed: dict[int, tuple[list[dict[str, Any]], dict[str, Any] | None]] = {}
    if batches:
        with ThreadPoolExecutor(
            max_workers=min(MAX_TENCENT_HYDRATION_WORKERS, len(batches)),
            thread_name_prefix="tencent-etf-hydration",
        ) as executor:
            futures = {
                executor.submit(hydrate_batch, offset, batch): offset
                for offset, batch in batches
            }
            for future in as_completed(futures):
                offset, batch_rows, failure = future.result()
                completed[offset] = (batch_rows, failure)

    rows: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for offset, _batch in batches:
        batch_rows, failure = completed.get(offset, ([], {"offset": offset, "count": len(_batch), "error": "missing hydration result"}))
        rows.extend(batch_rows)
        if failure:
            failures.append(failure)
    return rows, {
        "requested_identity_count": len(identities),
        "tencent_quote_count": len(rows),
        "tencent_failed_batch_count": len(failures),
        "tencent_failures": failures,
        "tencent_hydration_batch_count": len(batches),
        "tencent_hydration_workers": min(MAX_TENCENT_HYDRATION_WORKERS, len(batches)) if batches else 0,
    }


def _identity_catalog(rows, market_date):
    identities = sorted([{"code": str(row.get("code") or ""), "market_id": row.get("market_id"),
                          "name": str(row.get("name") or row.get("code") or ""),
                          "identity_source": "HITHINK_ETF_CATEGORY_ENUMERATION"}
                         for row in rows], key=lambda row: row["code"])
    codes = [row["code"] for row in identities]
    if (len(codes) < MIN_BROAD_ETF_UNIVERSE_COUNT or len(set(codes)) != len(codes)
            or any(not re.fullmatch(r"\d{6}", code) for code in codes)
            or any(row["market_id"] not in {0, 1} for row in identities)):
        return None
    digest = hashlib.sha256(json.dumps(identities, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"market_date": market_date, "source": "HITHINK_ETF_CATEGORY_ENUMERATION",
            "observed_at_beijing": datetime.now(BEIJING).isoformat(timespec="seconds"),
            "identity_digest": digest, "identities": identities,
            "semantics": "IDENTITY_ONLY_NEVER_REUSE_QUOTES_OR_CANDIDATES"}


def _prior_identity_catalog(root, market_date, required_history_end_date):
    try:
        artifact = json.loads((root / "data/state/formal_discovery_current.json").read_text(encoding="utf-8"))
        catalog = (artifact.get("discovery") or {}).get("identity_catalog") or {}
        if catalog.get("market_date") not in {market_date, required_history_end_date}:
            return None
        if str(artifact.get("market_date") or "") > market_date:
            return None
        observed = _quote_datetime(catalog.get("observed_at_beijing"))
        if not observed or observed.date().isoformat() != catalog.get("market_date") or observed > datetime.now(BEIJING):
            return None
        rebuilt = _identity_catalog(catalog.get("identities") or [], catalog["market_date"])
        if rebuilt and rebuilt["identity_digest"] == catalog.get("identity_digest"):
            return catalog
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def fetch_reconciled_broad_etf_spot(market_date: str, prior_catalog=None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build the broad ETF universe from the stable identity-plus-quote path.

    Hithink supplies the ETF identity master and Tencent supplies current
    quotes. Eastmoney remains available for supplemental validation, but its
    availability no longer gates Discovery.
    """
    hithink_started = time.monotonic()
    try:
        hithink_master = fetch_hithink_etf_master()
    except Exception as exc:
        hithink_master = []
        hithink_error = str(exc)[-500:]
    else:
        hithink_error = None
    hithink_elapsed = round(time.monotonic() - hithink_started, 3)
    primary_identity_count = len(hithink_master)
    supplemental_error = None
    supplemental_used = False
    current_catalog = _identity_catalog(hithink_master, market_date)
    # A failed or implausibly truncated enumeration never destroys the
    # previous full roster. A previous roster supplies identities only.
    fallback = bool(prior_catalog and (not current_catalog or
                    len(current_catalog["identities"]) < len(prior_catalog["identities"]) * 0.9))
    if fallback:
        hithink_master = prior_catalog["identities"]
        current_catalog = prior_catalog
    if not hithink_master:
        # Cold start only: existing supplemental enumeration may supply a
        # partial identity set, never its prices or a verified full catalogue.
        try:
            by_code = {}
            for row in fetch_broad_etf_spot(timeout=6):
                code = str(row.get("code") or "")
                if re.fullmatch(r"\d{6}", code) and row.get("market_id") in {0,1}:
                    by_code[code] = {"code": code, "name": str(row.get("name") or code),
                                     "market_id": row["market_id"], "identity_source": "EASTMONEY_SUPPLEMENTAL_ENUMERATION"}
            hithink_master = list(by_code.values())
            supplemental_used = bool(hithink_master)
        except Exception as exc:
            supplemental_error = str(exc)[-300:]
    if not hithink_master:
        raise RuntimeError(f"ETF identity master unavailable; hithink={hithink_error}; supplemental={supplemental_error}")

    hydration_started = time.monotonic()
    hydrated, hydration_meta = _hydrate_tencent_identities(hithink_master)
    hydration_elapsed = round(time.monotonic() - hydration_started, 3)
    return hydrated, {
        **hydration_meta,
        "universe_mode": ("HITHINK_RETAINED_IDENTITY_TENCENT_REHYDRATION" if fallback else
                          "SUPPLEMENTAL_IDENTITY_TENCENT_REHYDRATION" if supplemental_used else "HITHINK_TENCENT_PRIMARY"),
        "primary_source": "HITHINK_ETF_MASTER_PLUS_TENCENT",
        "eastmoney_count": len(hithink_master) if supplemental_used else 0,
        "hithink_identity_count": primary_identity_count,
        "eastmoney_error": supplemental_error,
        "hithink_error": hithink_error,
        "fallback_used": fallback or supplemental_used,
        "fallback_source": "RETAINED_VERIFIED_IDENTITY_CATALOG" if fallback else
                           "EASTMONEY_SUPPLEMENTAL_IDENTITY_ONLY" if supplemental_used else None,
        "identity_catalog": current_catalog,
        "identity_catalog_status": "PREVIOUS_IDENTITY_ONLY" if fallback else
                                  "SUPPLEMENTAL_IDENTITY_ONLY" if supplemental_used else
                                  ("CURRENT" if current_catalog else "UNVERIFIED"),
        "identity_catalog_count": len(hithink_master),
        "reconciled_count": len(hydrated),
        "source_elapsed_seconds": {"hithink": hithink_elapsed, "tencent": hydration_elapsed},
        "source_join_elapsed_seconds": hithink_elapsed + hydration_elapsed,
        "supplemental_hydration_elapsed_seconds": hydration_elapsed,
        "eastmoney_role": "SUPPLEMENTAL_VALIDATION_ONLY",
    }

def _secid(code: str, market_id: int | None = None) -> str:
    market = market_id if market_id in {0, 1} else (1 if str(code).startswith("5") else 0)
    return f"{market}.{code}"


def fetch_eastmoney_daily_history(code: str, market_id: int, end_date: str, limit: int = 90) -> list[dict[str, Any]]:
    payload = _request_json(HISTORY_URL, {
        "secid": _secid(code, market_id),
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": 101, "fqt": 0, "end": end_date.replace("-", ""), "lmt": limit,
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
    })
    klines = ((payload.get("data") or {}).get("klines") or [])
    rows = []
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 7:
            continue
        rows.append({
            "date": parts[0], "open": _num(parts[1]), "close": _num(parts[2]),
            "high": _num(parts[3]), "low": _num(parts[4]),
            "volume": _num(parts[5]), "amount": _num(parts[6]), "_provider": "eastmoney_push2his",
        })
    return [x for x in rows if x["date"] and x["close"] is not None]


def fetch_hithink_daily_history_bounded(code: str, market_id: int, end_date: str, limit: int = 90, *, start_date: str | None = None) -> list[dict[str, Any]]:
    """Fetch bounded raw ETF daily bars from the existing Hithink Finance API credential."""
    api_key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("HITHINK_FINANCE_API_KEY is not configured")
    suffix = "SH" if market_id == 1 else "SZ"
    end = datetime.fromisoformat(end_date).replace(tzinfo=BEIJING) + timedelta(days=1) - timedelta(milliseconds=1)
    start = datetime.fromisoformat(start_date).replace(tzinfo=BEIJING) if start_date else end - timedelta(days=180)
    params = {
        "thscode": f"{code}.{suffix}", "interval": "1d",
        "start": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000),
    }
    req = Request(
        f"https://fuyao.aicubes.cn/api/fund/market/historical?{urlencode(params)}",
        headers={"X-api-key": api_key, "Accept": "application/json", "User-Agent": "ETF-Swing-System/2.2.14"},
    )
    with urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"hithink history business error: {payload.get('code')} {payload.get('message')}")
    data = payload.get("data") or {}
    if str(data.get("thscode") or "").upper() != f"{code}.{suffix}" or data.get("interval") != "1d":
        raise RuntimeError("unexpected hithink history identity")
    rows = []
    for row in data.get("item") or []:
        date_ms = row.get("date_ms")
        if date_ms in (None, ""):
            continue
        day = datetime.fromtimestamp(int(date_ms) / 1000, timezone.utc).astimezone(BEIJING).date().isoformat()
        rows.append({
            "date": day, "open": _num(row.get("open_price")), "close": _num(row.get("close_price")),
            "high": _num(row.get("high_price")), "low": _num(row.get("low_price")),
            "volume": _num(row.get("volume")), "amount": _num(row.get("turnover")), "_provider": "hithink_finance_history",
        })
    rows = [x for x in rows if x["date"] and x["close"] is not None and x["date"] <= end_date
            and (not start_date or x["date"] >= start_date)]
    rows.sort(key=lambda x: x["date"])
    return rows[-limit:]


def fetch_tencent_daily_history_bounded(code: str, market_id: int, end_date: str, limit: int = 90) -> list[dict[str, Any]]:
    try:
        from scripts.tencent_quote import fetch_tencent_daily_history
    except ModuleNotFoundError:
        from tencent_quote import fetch_tencent_daily_history

    suffix = "SH" if market_id == 1 else "SZ"
    end = datetime.fromisoformat(end_date).date()
    start = end - timedelta(days=180)
    rows, _meta = fetch_tencent_daily_history(
        f"{code}.{suffix}", start, end, adjustment="none", timeout=10, page_size=180, window_days=181
    )
    normalized = []
    for row in rows[-limit:]:
        normalized.append({
            "date": str(row.get("date") or ""), "open": _num(row.get("open")), "close": _num(row.get("close")),
            "high": _num(row.get("high")), "low": _num(row.get("low")), "volume": _num(row.get("volume")),
            "amount": _num(row.get("amount")), "_provider": "tencent_qq_history",
        })
    return [x for x in normalized if x["date"] and x["close"] is not None]


def fetch_daily_history(code: str, market_id: int, end_date: str, limit: int = 90) -> list[dict[str, Any]]:
    """Independent-provider bounded repair for Discovery completed daily bars."""
    errors = []
    try:
        rows = fetch_hithink_daily_history_bounded(code, market_id, end_date, limit)
        if rows:
            return rows
        errors.append("hithink_finance_history:empty")
    except Exception as exc:
        errors.append(f"hithink_finance_history:{type(exc).__name__}:{exc}")
    try:
        rows = fetch_tencent_daily_history_bounded(code, market_id, end_date, limit)
        if rows:
            return rows
        errors.append("tencent_qq_history:empty")
    except Exception as exc:
        errors.append(f"tencent_qq_history:{type(exc).__name__}:{exc}")
    try:
        rows = fetch_eastmoney_daily_history(code, market_id, end_date, limit)
        if rows:
            return rows
        errors.append("eastmoney_push2his:empty")
    except Exception as exc:
        errors.append(f"eastmoney_push2his:{type(exc).__name__}:{exc}")
    raise RuntimeError("historical provider chain exhausted; " + " | ".join(errors))


def required_completed_history_date(root: Path, execution_date: str, *, include_execution_date: bool = False) -> str:
    """Latest fully completed A-share session available at the execution point."""
    calendar_path = root / "config/market/a_share_trading_calendar_2026.json"
    closed: set[str] = set()
    if calendar_path.exists():
        try:
            closed = set(json.loads(calendar_path.read_text(encoding="utf-8")).get("closed_dates") or [])
        except Exception:
            closed = set()
    day = datetime.fromisoformat(execution_date).date()
    if not include_execution_date:
        day -= timedelta(days=1)
    for _ in range(370):
        iso = day.isoformat()
        if day.weekday() < 5 and iso not in closed:
            return iso
        day -= timedelta(days=1)
    raise RuntimeError(f"cannot resolve required completed-history PIT for {execution_date}")


def _history_is_current_for_required_date(rows: list[dict[str, Any]] | None, required_history_end_date: str) -> bool:
    if not rows:
        return False
    usable_dates = {str(row.get("date") or "") for row in rows if row.get("date")}
    return required_history_end_date in usable_dates


def _history_snapshot_path(root: Path, market_date: str) -> Path:
    return root / "data/market/discovery_history" / f"{market_date}.json"


def load_discovery_history_snapshot(root: Path, market_date: str) -> dict[str, list[dict[str, Any]]]:
    path = _history_snapshot_path(root, market_date)
    if not path.exists():
        return {}
    obj = maintenance.archive(root, market_date)
    histories = obj.get("histories") or {}
    return {str(code): rows for code, rows in histories.items() if isinstance(rows, list) and len(rows) >= MIN_HISTORY}


def persist_discovery_history_snapshot(root: Path, market_date: str, histories: dict[str, list[dict[str, Any]]], broad_close_reference=None, maintenance_attempts=None) -> None:
    path = _history_snapshot_path(root, market_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = maintenance.archive(root, market_date)
    old_reference = previous.get("broad_close_reference") or {}
    reference = old_reference
    if broad_close_reference and len(broad_close_reference.get("bars") or {}) > len(old_reference.get("bars") or {}):
        reference = broad_close_reference
    prior_histories=previous.get("histories") or {}
    merged_histories=dict(prior_histories)
    for code,series in histories.items():
        old=prior_histories.get(code) or []
        old_end=max((str(x.get("date") or "") for x in old),default="")
        new_end=max((str(x.get("date") or "") for x in series),default="")
        if new_end>=old_end:  # an isolated earlier-cutoff replay cannot rewind a later seed
            merged_histories[code]=series
    payload = {
        **previous,
        "schema_version": "1.0",
        "market_date": market_date,
        "semantics": "NODE_LOCAL_REUSABLE_COMPLETED_HISTORY_INPUT_NOT_MANAGEMENT_STATE_NOT_TRADE_AUTHORITY",
        "histories": merged_histories,
        **maintenance.merge_research_fields(previous, {"maintenance_attempts": maintenance_attempts or {}}),
    }
    if reference:
        payload["broad_close_reference"] = reference
    maintenance.write_archive(root, market_date, payload)


def _broad_close_reference(rows, snapshot, market_date):
    if str(snapshot.get("node") or "").lower() not in {"close", "1500"}:
        return None
    if snapshot.get("market_date") != market_date or snapshot.get("quality_status") != "PASS" or snapshot.get("market_phase") not in {"POST_CLOSE_GRACE", "OUTSIDE_SESSION"}:
        return None
    bars = {}
    for row in rows:
        proof = row.get("_discovery_quote_time") or {}
        quote_time = _quote_datetime(proof.get("effective_market_time_beijing"))
        if proof.get("status") != "DIRECTIONAL_ELIGIBLE" or not quote_time or quote_time.date().isoformat() != market_date or quote_time.time() != clock_time(15,0):
            continue
        verified = row.get("_verified_spot_row") or {}
        provider = verified.get("provider_used") or verified.get("provider") if verified else row.get("broad_quote_source")
        if str(provider or "").lower() != "tencent_qq":
            continue
        fields = {k: _num(row.get(k)) for k in ("price", "open", "high", "low", "volume", "amount", "prev_close")}
        if (any(v is None or v <= 0 for v in fields.values()) or
                not fields["low"] <= min(fields["open"], fields["price"]) <= max(fields["open"], fields["price"]) <= fields["high"]):
            continue
        bars[str(row["code"])] = {**fields, "close": fields["price"], "date": market_date,
            "_provider": "tencent_qq_verified_close_reference",
            "effective_market_time_beijing": quote_time.isoformat(),
            "provider_observed_quote_time_beijing": (row.get("_retained_same_day_close_reference") or {}).get("provider_observed_quote_time_beijing")
                 if proof.get("reason") == "RETAINED_VERIFIED_COMPLETED_CLOSE_REFERENCE" else proof.get("provider_observed_quote_time_beijing")}
        bars[str(row["code"])].pop("price", None)
    return {"market_date": market_date, "source": "TENCENT_QQ",
            "source_snapshot_digest": hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "source_snapshot_as_of_beijing": snapshot.get("captured_at_beijing"),
            "semantics": "COMPLETED_SESSION_LIGHTWEIGHT_FEATURES_NOT_FULL_HISTORY_NOT_TRADE_QUOTE",
            "bars": bars} if bars else None


def _same_day_close_reference(root, market_date, snapshot):
    """Read only the already verified completed-close batch for late close nodes."""
    if str(snapshot.get("node") or "").lower() not in {"close", "1500"}:
        return {}
    try:
        payload = json.loads(_history_snapshot_path(root, market_date).read_text(encoding="utf-8"))
        packet = payload.get("broad_close_reference") or {}
        observed = _quote_datetime(packet.get("source_snapshot_as_of_beijing"))
        cutoff = _quote_datetime(snapshot.get("captured_at_beijing"))
        if (packet.get("market_date") != market_date or packet.get("source") != "TENCENT_QQ"
                or not observed or not cutoff or observed > cutoff or observed.date().isoformat() != market_date):
            return {}
        original = json.loads((root / "data/market/snapshots" / observed.strftime("%Y-%m-%d_%H%M%S.json")).read_text(encoding="utf-8"))
        digest = hashlib.sha256(json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if digest != packet.get("source_snapshot_digest") or original.get("node") != "close" or original.get("market_date") != market_date or original.get("quality_status") != "PASS":
            return {}
        return packet.get("bars") or {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _load_broad_close_history(root, dates):
    result, dated = {}, {}
    for day in dates:
        path = _history_snapshot_path(root, day)
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("market_date") != day:
                continue
            if day in dates[-5:]:
                for code, history in (payload.get("histories") or {}).items():
                    if isinstance(history, list) and history:
                        old_end = max((str(x.get("date") or "") for x in dated.get(code, [])), default="")
                        new_end = max((str(x.get("date") or "") for x in history), default="")
                        if new_end in dates[-5:] and new_end < day and new_end > old_end:
                            dated[code] = history
            ref = payload.get("broad_close_reference") or {}
            if ref.get("market_date") != day or ref.get("source") != "TENCENT_QQ" or not ref.get("source_snapshot_digest"):
                continue
            for code, bar in (ref.get("bars") or {}).items():
                if (bar.get("date") == day and bar.get("_provider") == "tencent_qq_verified_close_reference"
                        and bar.get("effective_market_time_beijing") == f"{day}T15:00:00+08:00"
                        and (_num(bar.get("close")) or 0) > 0):
                    result.setdefault(code, []).append(bar)
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return result, dated


def _dated_repair_lead(row, history, dates):
    # An explicitly dated prior structural clue can earn validation work, not
    # current feature status. No use of a future archive or stale price.
    if not history or row.get("_pit_completed_features") or row.get("_product_evidence_guard") or (row.get("_discovery_quote_time") or {}).get("status") != "DIRECTIONAL_ELIGIBLE":
        return row
    end = max((str(bar.get("date") or "") for bar in history), default="")
    if end not in dates[-5:] or end == dates[-1]:
        return row
    last = next((bar.get("close") for bar in history if bar.get("date") == end), None)
    proof = (_pit_feature_history({"prev_close": last}, (history,), dates[:dates.index(end)+1]).get("_pit_completed_features") or {})
    returns = proof.get("returns_pct") or {}
    r20, r60 = _num(returns.get("20")), _num(returns.get("60"))
    if r20 is not None and r60 is not None and r20 > 0 and r60 <= 0:
        return {**row, "_dated_repair_lead": {"status": "DATED_VALIDATION_LEAD_ONLY", "as_of": end,
                    "returns_pct": returns, "provider": proof.get("provider"), "current_feature_status": "NOT_CONFIRMED"}}
    return row


def load_validated_history(root: Path, code: str, required_history_end_date: str, limit: int = 90) -> list[dict[str, Any]] | None:
    result_dir = root / "data/market/on_demand/results"
    best: tuple[str, Path] | None = None
    for path in result_dir.glob(f"*_{code}_*.json"):
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not obj.get("ok") or obj.get("asset_type") != "etf" or obj.get("mode") != "history":
            continue
        last_date, dataset = str(obj.get("last_date") or ""), obj.get("dataset")
        if not dataset or not last_date:
            continue
        candidate = root / str(dataset)
        if candidate.exists() and (best is None or last_date > best[0]):
            best = (last_date, candidate)
    if best is None:
        return None
    rows: list[dict[str, Any]] = []
    with best[1].open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if str(row.get("date") or "") > required_history_end_date:
                continue
            close = _num(row.get("close"))
            if close is None:
                continue
            rows.append({"date": str(row["date"]), "open": _num(row.get("open")), "high": _num(row.get("high")), "low": _num(row.get("low")), "close": close, "volume": _num(row.get("volume")), "amount": _num(row.get("amount"))})
    return rows[-limit:] if len(rows) >= MIN_HISTORY else None


def _volume_amount_trend(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Return descriptive volume/amount trend evidence without creating a hard gate.

    Ratios are computed within one history dataset, so provider unit scale does not
    affect the comparison. Missing or sparse fields remain explicitly unconfirmed.
    """
    result: dict[str, Any] = {}
    for field, label in (("volume", "volume"), ("amount", "amount")):
        values = [_num(row.get(field)) for row in rows]
        valid = [float(value) for value in values if value is not None and value > 0]
        coverage = len(valid) / len(rows) if rows else 0.0
        item: dict[str, Any] = {
            "status": "UNCONFIRMED",
            "field": field,
            "sample_count": len(rows),
            "valid_count": len(valid),
            "coverage": round(coverage, 4),
        }
        if len(rows) < VOLUME_TREND_MIN_HISTORY or len(valid) < VOLUME_TREND_MIN_HISTORY or coverage < VOLUME_TREND_MIN_VALID_RATIO:
            item["reason"] = "INSUFFICIENT_VALID_HISTORY"
            result[label] = item
            continue
        recent = valid[-5:]
        # Compare the latest five sessions with the preceding twenty sessions;
        # including the recent five in the baseline diluted genuine contraction.
        baseline = valid[-25:-5] if len(valid) >= 25 else valid[-20:]
        recent_avg = sum(recent) / len(recent)
        baseline_avg = sum(baseline) / len(baseline)
        ratio = recent_avg / baseline_avg if baseline_avg > 0 else None
        item.update({
            "status": "CONFIRMED" if ratio is not None else "UNCONFIRMED",
            "recent_5_avg": round(recent_avg, 6),
            "baseline_20_avg": round(baseline_avg, 6),
            "recent_vs_20d_ratio": round(ratio, 6) if ratio is not None else None,
            "trend": (
                "EXPANDING" if ratio is not None and ratio >= VOLUME_EXPANSION_RATIO
                else "CONTRACTING" if ratio is not None and ratio < 1 / VOLUME_EXPANSION_RATIO
                else "STABLE" if ratio is not None
                else "UNCONFIRMED"
            ),
            "unit_comparison": "WITHIN_SAME_PROVIDER_HISTORY_ONLY",
        })
        result[label] = item
    volume_trend = result["volume"].get("trend")
    amount_trend = result["amount"].get("trend")
    if volume_trend == "EXPANDING" and amount_trend == "EXPANDING":
        result["combined_signal"] = "VOLUME_AND_AMOUNT_EXPANDING"
    elif volume_trend == "CONTRACTING" and amount_trend == "CONTRACTING":
        result["combined_signal"] = "VOLUME_AND_AMOUNT_CONTRACTING"
    elif volume_trend in {None, "UNCONFIRMED"} or amount_trend in {None, "UNCONFIRMED"}:
        result["combined_signal"] = "PARTIAL_OR_UNCONFIRMED"
    else:
        result["combined_signal"] = "MIXED_OR_STABLE"
    return result


def _ret(closes: list[float], sessions: int) -> float | None:
    if len(closes) <= sessions or closes[-sessions - 1] <= 0:
        return None
    return closes[-1] / closes[-sessions - 1] - 1.0


def _max_drawdown(closes: list[float]) -> float:
    peak = 0.0
    worst = 0.0
    for value in closes:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return abs(worst)


def classify_states(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    closes = [float(x["close"]) for x in rows if _num(x.get("close")) is not None]
    if len(closes) < MIN_HISTORY:
        return []
    states: list[dict[str, Any]] = []
    returns = {w: _ret(closes, w) for w in (5, 20, 40, 60)}
    positives = [w for w in (20, 40, 60) if returns.get(w) is not None and returns[w] > 0]
    drawdown = _max_drawdown(closes[-61:])
    if len(positives) >= 2 and drawdown <= 0.12:
        states.append({"state": "PERSISTENT_TREND", "evidence": {
            "window_returns": {str(k): round(v, 6) if v is not None else None for k, v in returns.items()},
            "positive_windows": positives, "max_drawdown_60": round(drawdown, 6),
        }})

    short_ret, long_ret = _ret(closes, 10), _ret(closes, 40)
    if short_ret is not None and long_ret is not None:
        gap = short_ret - long_ret * 10 / 40
        if gap >= 0.05:
            states.append({"state": "TREND_CHANGE", "evidence": {
                "direction": "STRENGTHENING", "return_10": round(short_ret, 6),
                "return_40": round(long_ret, 6), "short_vs_long_normalized_gap": round(gap, 6),
            }})

    five_ret, twenty_ret = returns.get(5), returns.get(20)
    if five_ret is not None and twenty_ret is not None:
        short_term_gap = five_ret - twenty_ret * 5 / 20
        if short_term_gap >= 0.05:
            states.append({"state": "SHORT_TERM_CHANGE", "evidence": {
                "direction": "SHORT_TERM_STRENGTHENING",
                "return_5": round(five_ret, 6),
                "return_20": round(twenty_ret, 6),
                "short_vs_medium_normalized_gap": round(short_term_gap, 6),
            }})

    window = closes[-41:]
    if len(window) == 41:
        prior, current = window[:-1], window[-1]
        prior_high, prior_low = max(prior), min(prior)
        if prior_high > 0:
            prior_drawdown = 1.0 - prior_low / prior_high
            recovered = (current - prior_low) / max(prior_high - prior_low, 1e-12)
            if prior_drawdown >= 0.08 and recovered >= 0.65 and current >= prior_high * 0.985:
                states.append({"state": "RECOVERY_BREAKOUT", "evidence": {
                    "prior_drawdown": round(prior_drawdown, 6),
                    "recovery_fraction": round(recovered, 6),
                    "distance_to_prior_high": round(current / prior_high - 1.0, 6),
                }})
    return states


def _state_names(rows: list[dict[str, Any]]) -> set[str]:
    return {str(x.get("state")) for x in classify_states(rows)}


def _broad_return_median(rows: list[dict[str, Any]]) -> float | None:
    values = sorted(x for row in rows if (x := _num(row.get("change_pct"))) is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0



def _apply_external_driver_triggers(rows: list[dict[str, Any]], context: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Attach Hyperliquid evidence to existing A-share rows; never creates ETF rows."""
    if not context or str(context.get("quality_status") or "").upper() not in {"PASS", "DEGRADED"}:
        return rows
    mappings = context.get("mapping") or []
    # Accept both the historical list and the canonical object-keyed
    # projection; never iterate object keys as if they were observations.
    raw_observations = context.get("observations") or []
    if isinstance(raw_observations, dict):
        observation_items = [
            item for item in raw_observations.values() if isinstance(item, dict)
        ]
    elif isinstance(raw_observations, list):
        observation_items = [
            item for item in raw_observations if isinstance(item, dict)
        ]
    else:
        observation_items = []
    observations = {}
    for item in observation_items:
        raw_asset = item.get("asset")
        asset_name = (
            str(raw_asset.get("name") or "")
            if isinstance(raw_asset, dict)
            else str(raw_asset or item.get("object_name") or "")
        )
        if asset_name:
            observations[asset_name] = item
    by_code: dict[str, list[dict[str, Any]]] = {}
    for mapping in mappings:
        asset = str(mapping.get("asset") or "")
        observation = observations.get(asset)
        if not observation:
            continue
        raw = observation.get("context") or {}
        def number(key: str) -> float | None:
            return _num(raw.get(key))
        mark, prev = number("markPx"), number("prevDayPx")
        premium, funding = number("premium"), number("funding")
        if mark is None or prev in (None, 0):
            continue
        direction = "SUPPORTIVE" if mark > prev else ("NEGATIVE" if mark < prev else "NEUTRAL")
        crowding = "ELEVATED" if abs(funding or 0) >= 0.0001 or abs(premium or 0) >= 0.002 else "NORMAL"
        evidence = {
            "asset": asset, "dex": observation.get("dex"), "family": mapping.get("family"),
            "direction": direction, "crowding": crowding, "mark": mark,
            "oracle": number("oraclePx"), "premium": premium, "funding": funding,
            "open_interest": number("openInterest"), "day_notional_volume": number("dayNtlVlm"),
            "provider_timestamp": observation.get("provider_timestamp"),
            "provider_timestamp_status": observation.get("provider_timestamp_status"),
            "as_of_collection_utc": observation.get("collected_at_utc"),
            "decision_effect": (
                "SUPPORT"
                if direction == "SUPPORTIVE" and crowding == "NORMAL"
                else "TIMING_FILTER"
                if direction == "SUPPORTIVE" and crowding == "ELEVATED"
                else "CONTRADICTION_AND_CROWDING"
                if direction == "NEGATIVE" and crowding == "ELEVATED"
                else "CONTRADICTION"
                if direction == "NEGATIVE"
                else "NO_INCREMENTAL_VALUE"
            ),
            "decision_effect_scope": [
                "opportunity_strength",
                "entry_timing",
                "holding_management",
                "capital_competition",
            ],
            "decision_boundary": "对象级外部证据可以改变机会强弱、入场时机、持仓管理和资本竞争判断，但不得独立生成交易权限、Trial、Confirm、金额、卖出份额或订单"
        }
        for code in mapping.get("etf_codes") or []:
            by_code.setdefault(str(code), []).append(evidence)
        mapping["_evidence_template"] = evidence
    enriched = []
    for row in rows:
        copy = dict(row)
        triggers = list(by_code.get(str(row.get("code") or ""), []))
        row_name = str(row.get("name") or "")
        for mapping in mappings:
            markers = [str(x) for x in (mapping.get("name_markers") or []) if str(x)]
            if markers and any(marker in row_name for marker in markers):
                template = mapping.get("_evidence_template")
                if template and template not in triggers:
                    triggers.append(template)
        if triggers:
            copy["_external_driver_triggers"] = triggers
        enriched.append(copy)
    return enriched

def _apply_cached_low_cost_history(row: dict[str, Any], cached: list[dict[str, Any]] | None, required_history_end_date: str) -> dict[str, Any]:
    """Add cached low-cost features without issuing any new history request."""
    if not cached:
        return row
    usable = [x for x in cached if str(x.get("date") or "") <= required_history_end_date and _num(x.get("close")) is not None]
    if len(usable) < 6:
        return row
    usable.sort(key=lambda x: str(x.get("date") or ""))
    if str(usable[-1].get("date") or "") != required_history_end_date:
        return row
    current = _num(usable[-1].get("close"))
    result = dict(row)
    for window, key in ((5, "_low_cost_return_5d_pct"), (10, "_low_cost_return_10d_pct"), (20, "_low_cost_return_20d_pct"), (60, "_low_cost_return_60d_pct")):
        if len(usable) > window:
            prior = _num(usable[-1 - window].get("close"))
            if prior and current is not None:
                result[key] = round((current / prior - 1) * 100, 4)
    if len(usable) >= 20:
        recent = [(_num(x.get("amount")) or 0) for x in usable[-5:]]
        baseline = [(_num(x.get("amount")) or 0) for x in usable[-20:]]
        if sum(baseline) > 0:
            result["_low_cost_amount_ratio_5d_20d"] = round((sum(recent) / 5) / (sum(baseline) / 20), 4)
    result["_low_cost_history_status"] = "CACHED"
    return result

def _pit_feature_history(row, histories, dates):
    """Choose one contiguous, same-provider, current completed-session suffix."""
    if not dates:
        return row
    chosen = []
    for history in histories:
        if not history:
            continue
        by_date = {}
        duplicate = False
        for bar in history:
            day = str(bar.get("date") or "")
            if day in dates:
                if day in by_date:
                    duplicate = True
                by_date[day] = bar
        if duplicate or not by_date.get(dates[-1]):
            continue
        provider = by_date[dates[-1]].get("_provider")
        previous = _num(row.get("prev_close"))
        last = _num(by_date[dates[-1]].get("close"))
        if not provider or not previous or not last or not math.isclose(last, previous, abs_tol=1e-6):
            continue
        suffix = []
        following = None
        for day in reversed(dates):
            bar = by_date.get(day)
            if not bar or bar.get("_provider") != provider or not (_num(bar.get("close")) or 0) > 0:
                break
            if following and following.get("prev_close") is not None and not math.isclose(_num(bar["close"]), _num(following["prev_close"]) or 0, abs_tol=1e-6):
                break
            suffix.append(bar)
            following = bar
        if len(suffix) > len(chosen):
            chosen = suffix[::-1]
    if len(chosen) < 6:
        return row
    clean = {k: v for k, v in row.items() if not k.startswith("_low_cost_") and k != "_pit_completed_features"}
    out = _apply_cached_low_cost_history(clean, chosen, dates[-1])
    out["_pit_completed_features"] = {
        "status": "CONFIRMED", "provider": chosen[-1]["_provider"],
        "start_date": chosen[0]["date"], "end_date": dates[-1], "sample_count": len(chosen),
        "reference_prev_close": chosen[-1]["close"],
        "returns_pct": {str(n): out.get(f"_low_cost_return_{n}d_pct") for n in (5,10,20,60)},
        "basis": "CONTIGUOUS_CANONICAL_SESSIONS_SAME_PROVIDER_PREV_CLOSE_MATCH",
    }
    lows = [_num(bar.get("low")) for bar in chosen[-5:]]
    if all(x is not None and x > 0 for x in lows):
        out["_pit_completed_features"]["prior_5d_low"] = min(lows)
    proof = out["_pit_completed_features"]
    proof["current_5d_return_anchor_close"] = chosen[-5]["close"]
    if len(chosen) >= 20:
        levels = [_num(bar.get("high")) for bar in chosen[-20:]]
        if all(x is not None and x > 0 for x in levels):
            proof["prior_20d_high"] = max(levels)
    highs = [_num(bar.get("high")) for bar in chosen[-5:]]
    if all(x is not None and x > 0 for x in highs):
        proof["prior_5d_high"] = max(highs)
        proof["prior_session_high"] = highs[-1]
    run = 0
    for current, previous in zip(reversed(chosen[1:]), reversed(chosen[:-1])):
        if _num(current["close"]) <= _num(previous["close"]):
            break
        run += 1
    proof["prior_consecutive_up_days"] = run
    if len(chosen) >= 25:
        ranges = []
        for bar in chosen[-25:]:
            hi, lo, cl = (_num(bar.get(k)) for k in ("high", "low", "close"))
            if None in (hi, lo, cl) or not 0 < lo <= cl <= hi:
                break
            ranges.append((hi - lo) / cl)
        if len(ranges) == 25 and sum(ranges[:20]) > 0:
            proof["prior_5d_range_vs_preceding_20d"] = (sum(ranges[-5:]) / 5) / (sum(ranges[:20]) / 20)
    proof["volume_amount_trend"] = _volume_amount_trend(chosen[-25:])
    proof.update(add_research_price_features(out, chosen))
    return out


def _fresh_pit_feature_history(row, histories, dates):
    # A previous price-only or provider proof must not survive a failed new
    # validation by virtue of being present in the input dictionary.
    clean={k:v for k,v in row.items() if not k.startswith("_low_cost_") and k!="_pit_completed_features"}
    return _pit_feature_history(clean,histories,dates)


def _apply_price_bridge(row, seed, packets, dates):
    """Use exact consecutive raw closes for cheap features only, not full admission."""
    bars, proof = maintenance.price_bridge(seed, packets, str(row.get("code") or ""), dates, row.get("prev_close"))
    if not bars:
        return row
    clean = {k:v for k,v in row.items() if not k.startswith("_low_cost_") and k != "_pit_completed_features"}
    out = _apply_cached_low_cost_history(clean, bars, dates[-1])
    out.pop("_low_cost_amount_ratio_5d_20d", None)
    out["_low_cost_history_status"] = "PRICE_BRIDGE"
    out["_pit_completed_features"] = {**proof, "end_date": dates[-1], "start_date": bars[0]["date"],
        "reference_prev_close": bars[-1]["close"], "provider": "VERIFIED_PRICE_CHAIN",
        "returns_pct": {str(n):out.get(f"_low_cost_return_{n}d_pct") for n in (5,10,20,60)},
        "basis":"CONTIGUOUS_VERIFIED_PRICE_LINKS_ONLY"}
    p = out["_pit_completed_features"]
    if len(bars) >= 5:
        p["current_5d_return_anchor_close"] = bars[-5]["close"]
    if len(bars) >= 20:
        levels = [_num(bar.get("high")) for bar in bars[-20:]]
        if all(x is not None and x > 0 for x in levels):
            p["prior_20d_high"] = max(levels)
    lows, highs = [_num(b.get("low")) for b in bars[-5:]], [_num(b.get("high")) for b in bars[-5:]]
    if all(x is not None and x>0 for x in lows+highs):
        p.update(prior_5d_low=min(lows), prior_5d_high=max(highs), prior_session_high=highs[-1])
    run=0
    for a,b in zip(reversed(bars[1:]),reversed(bars[:-1])):
        if a["close"]<=b["close"]:break
        run+=1
    p["prior_consecutive_up_days"]=run
    if len(bars)>=25:
        r=[]
        for b in bars[-25:]:
            hi,lo,cl=(_num(b.get(k)) for k in ("high","low","close"))
            if None in (hi,lo,cl) or not 0<lo<=cl<=hi:break
            r.append((hi-lo)/cl)
        if len(r)==25 and sum(r[:20])>0:p["prior_5d_range_vs_preceding_20d"]=(sum(r[-5:])/5)/(sum(r[:20])/20)
    p.update(add_research_price_features(out, bars))
    return out


def _price_bridge_validation_lead(row):
    p=row.get("_pit_completed_features") or {}
    if (p.get("status")!="CONFIRMED_PRICE_ONLY" or p.get("sample_count",0)<MIN_HISTORY
        or row.get("_product_evidence_guard") or not _opportunity_eligible(row)
        or (row.get("_discovery_quote_time") or {}).get("status")!="DIRECTIONAL_ELIGIBLE"):
        return None
    r5,r20,r60=(_num((p.get("returns_pct") or {}).get(str(n))) for n in (5,20,60))
    price,opening,high,low,daily,amount=(_num(row.get(k)) for k in ("price","open","high","low","change_pct","amount"))
    priorlow,priorhigh,previoushigh,run,compression=(_num(p.get(k)) for k in ("prior_5d_low","prior_5d_high","prior_session_high","prior_consecutive_up_days","prior_5d_range_vs_preceding_20d"))
    med=_num(row.get("_broad_return_median_pct"))
    if None in (r5,r20,r60,price,opening,high,low,daily,amount,priorlow,priorhigh,previoushigh,run,med) or not 0<priorlow<=low<=min(opening,price)<=max(opening,price)<=high or amount<MIN_AMOUNT or price<=priorlow:
        return None
    path=None
    if daily>=med and compression is not None and compression<=.75 and price>=priorhigh and run<=2:
        path="EARLY_COMPRESSION_BREAKOUT"
    elif daily>=med and r20<=0 and r5>r20/4 and price>opening and price>=previoushigh and run<=1:
        path="EARLY_FIRST_RECLAIM"
    elif r20>0 and daily<=0 and ((r60>0 and r5>=-3) or (r60<=0 and r5>0 and daily>=med)) and high>low and (price-low)/(high-low)>=.6 and price>=opening and price/priorlow-1<=.035:
        path="EARLY_CONTROLLED_PULLBACK"
    return {"path":path,"status":"PRICE_BRIDGE_VALIDATION_LEAD_ONLY","history_through":p.get("end_date"),
            "falsifier":"BREAK_PRIOR_5_SESSION_LOW_OR_LOSS_OF_IDENTIFIED_PRICE_STRUCTURE",
            "requires_full_provider_history_and_current_volume_amount_review":True} if path else None


def _effective_completed_r60(row):
    # The raw spot return remains untouched; completed-history return is a
    # distinct, independently qualified fallback for current path selection.
    raw = _num(row.get("return_60d_pct"))
    if raw is not None:
        return raw
    proof = row.get("_pit_completed_features") or {}
    return _num((proof.get("returns_pct") or {}).get("60")) if proof.get("status") in {"CONFIRMED","CONFIRMED_PRICE_ONLY"} else None


def _research_pullback_evidence(row, broad_median=None):
    proof = row.get("_pit_completed_features") or {}
    if proof.get("status") != "CONFIRMED" or row.get("_product_evidence_guard"):
        return None
    if (row.get("_discovery_quote_time") or {}).get("status") != "DIRECTIONAL_ELIGIBLE":
        return None
    r = proof.get("returns_pct") or {}
    r5, r10, r20, r60 = (_num(r.get(str(n))) for n in (5,10,20,60))
    daily, low, price, prior_low = (_num(x) for x in (row.get("change_pct"), row.get("low"), row.get("price"), proof.get("prior_5d_low")))
    if None in (r5, r10, r20, daily, low, price, prior_low) or not 0 < prior_low <= low <= price:
        return None
    trends = proof.get("volume_amount_trend") or {}
    if (r60 is not None and r20 > 0 and r60 <= 0 and r5 > 0 and daily <= 0
            and all((trends.get(k) or {}).get("status") == "CONFIRMED"
                    and trends[k].get("trend") != "CONTRACTING" for k in ("volume", "amount"))):
        return {"path": "MEDIUM_REPAIR_PULLBACK", "status": "INDEPENDENT_EARLY_EVIDENCE",
                "history": proof, "current_low": low, "current_return_pct": daily,
                "falsifier": "BREAK_PRIOR_5_SESSION_LOW_OR_LOSS_OF_MEDIUM_REPAIR",
                "authority": "EARLY_DISCOVERY_ONLY"}
    if (r20 < 0 and r5 > r20/4 and r5 >= r10/2 and broad_median is not None and daily >= broad_median):
        return {"path": "WEAK_REPAIR_STABILIZATION", "status": "VALIDATION_LEAD_ONLY",
                "history": proof, "current_low": low, "current_return_pct": daily,
                "relative_return_pct": daily-broad_median,
                "falsifier": "BREAK_PRIOR_5_SESSION_LOW_OR_RELATIVE_STABILIZATION",
                "authority": "VALIDATION_ONLY_EXISTING_ADMISSION_GATE"}
    return None


def _active_early_evidence(row: dict[str, Any], broad_median: float | None = None) -> dict[str, Any] | None:
    """Independent completed setup plus current feedback; never a trade permit.

    The preceding session's high/low and rolling context are frozen before
    the current node. Contraction is not intrinsically a veto when price
    reclaims an identified level and current participation actually recovers.
    """
    proof = row.get("_pit_completed_features") or {}
    if (proof.get("status") != "CONFIRMED" or proof.get("sample_count", 0) < MIN_HISTORY
            or row.get("_product_evidence_guard")
            or (row.get("_discovery_quote_time") or {}).get("status") != "DIRECTIONAL_ELIGIBLE"
            or not _opportunity_eligible(row)):
        return None
    r5, r10, r20, r60 = (_num((proof.get("returns_pct") or {}).get(str(n))) for n in (5, 10, 20, 60))
    price, opening, high, low, previous, amount, daily = (
        _num(row.get(k)) for k in ("price", "open", "high", "low", "prev_close", "amount", "change_pct"))
    prior_low, prior_high, previous_high, run, compression = (_num(proof.get(k)) for k in (
        "prior_5d_low", "prior_5d_high", "prior_session_high", "prior_consecutive_up_days",
        "prior_5d_range_vs_preceding_20d"))
    med = broad_median if broad_median is not None else _num(row.get("_broad_return_median_pct"))
    if (None in (r5, r10, r20, daily, price, opening, high, low, previous, amount,
                 prior_low, prior_high, previous_high, run, med)
            or not 0 < prior_low <= low <= price <= high or not low <= opening <= high
            or not 0 < previous <= previous_high <= prior_high or amount < MIN_AMOUNT
            or price <= prior_low):
        return None
    # Current amount is cumulative CNY, compared with completed daily CNY.
    # Early intraday data cannot be extrapolated to a full-session figure.
    trends = proof.get("volume_amount_trend") or {}
    amount_trend = trends.get("amount") or {}
    volume_trend = trends.get("volume") or {}
    avg_amount = _num(amount_trend.get("recent_5_avg"))
    avg_volume = _num(volume_trend.get("recent_5_avg"))
    volume = _num(row.get("volume"))
    verified = row.get("_verified_spot_row") or {}
    direct_source = row.get("broad_quote_source")
    if verified:
        # Overlaid fields must belong to the same verified object packet;
        # never retain the broad quote's old volume/amount as current proof.
        same_amount = (_num(verified.get("amount")) == amount and
                       verified.get("amount_unit") == "CNY")
        same_volume = (_num(verified.get("volume")) is not None and
                       _num(verified.get("volume")) == _num(row.get("volume")) and
                       verified.get("volume_unit") == "share")
    else:
        same_amount = direct_source in {"TENCENT_QQ","EASTMONEY_PUSH2"}
        same_volume = direct_source == "TENCENT_QQ"
    amount_recovered = (same_amount and amount_trend.get("status") == "CONFIRMED"
                        and avg_amount and amount >= avg_amount)
    # Hithink and verified direct Tencent close history volumes are shares.
    # Require explicit current normalized shares or direct Tencent source.
    shares_comparable = same_volume and proof.get("provider") in {"hithink_finance_history", "tencent_qq_verified_close_reference"}
    volume_recovered = (shares_comparable and volume_trend.get("status") == "CONFIRMED"
                        and avg_volume and volume is not None and volume >= avg_volume)
    contracted = any((trends.get(k) or {}).get("trend") == "CONTRACTING" for k in ("volume", "amount"))
    stamp = _quote_datetime((row.get("_discovery_quote_time") or {}).get("effective_market_time_beijing"))
    intraday = bool(stamp and (clock_time(9,30) <= stamp.time() <= clock_time(11,30)
                              or clock_time(13,0) <= stamp.time() < clock_time(15,0)))
    # No verified same-time broad cumulative history exists yet. Do not
    # extrapolate partial-day turnover. A fully specified price setup with
    # current liquidity may receive an EARLY evaluation with participation
    # explicitly pending, never a mature route on that evidence alone.
    staged = bool(intraday and same_amount and amount_trend.get("status") == "CONFIRMED"
                  and avg_amount and not amount_recovered and high > low
                  and (price - low)/(high - low) >= .6 and price > opening)
    participation = ("FULL_DAY_BASELINE_REACHED" if amount_recovered else
                     "INTRADAY_CONFIRMATION_PENDING" if staged else "NOT_CONFIRMED")
    path = None
    basis = None
    if daily >= med and compression is not None and compression <= .75 and price >= prior_high and (amount_recovered or staged) and run <= 2:
        path, basis = "EARLY_COMPRESSION_BREAKOUT", "COMPLETED_RANGE_COMPRESSION_AND_CURRENT_BREAKOUT"
    elif (daily >= med and price > opening and price >= previous_high and (amount_recovered or staged)
          and ((r20 <= 0 and r5 > r20 / 4 and run <= 1)
               or (contracted and r20 <= 3 and r5 >= r20 / 4 and run <= 2
                   and (volume_recovered or staged)))):
        path, basis = "EARLY_FIRST_RECLAIM", "COMPLETED_WEAKNESS_IMPROVING_AND_CURRENT_RECLAIM"
    elif (r60 is not None and r20 > 0 and daily <= 0 and
          ((r60 > 0 and r5 >= -3) or (r60 <= 0 and r5 > 0 and daily >= med))
          and high > low and (price - low) / (high - low) >= .6 and price >= opening
          and price / prior_low - 1 <= .035):
        path, basis = "EARLY_CONTROLLED_PULLBACK", "COMPLETED_MEDIUM_TREND_AND_CURRENT_LOW_HOLD"
    elif (contracted and shares_comparable and amount_recovered and volume_recovered
          and r20 > 0 and r5 > 0 and r10 > 0 and daily >= med
          and price >= prior_high and price > opening and high > low
          and (price - low)/(high - low) >= .6
          and (_num(amount_trend.get("baseline_20_avg")) or math.inf) <= amount
          and (_num(volume_trend.get("baseline_20_avg")) or math.inf) <= volume):
        # Real participation has recovered beyond both historical windows;
        # historical contraction remains disclosed. This differs from the
        # first-reclaim rule (a longer advance is not an early first reclaim).
        path, basis = "EARLY_PARTICIPATION_RECOVERY", "PRIOR_CONTRACTION_CURRENT_VALIDATED_BREAKOUT_AND_PARTICIPATION_RECOVERY"
    if not path:
        return None
    # A contracted prior trend may be validated by genuine current recovery
    # or a controlled pullback; it remains an explicit adverse fact for MASTER.
    return {"path": path, "status": "INDEPENDENT_EARLY_EVIDENCE", "basis": basis,
            "history_through": proof.get("end_date"), "history_provider": proof.get("provider"),
            "completed_returns_pct": dict(proof["returns_pct"]), "prior_low": prior_low,
            "prior_high": prior_high, "previous_high": previous_high,
            "prior_consecutive_up_days": run, "prior_range_compression_ratio": compression,
            "current_price": price, "current_low": low, "current_return_pct": daily,
            "current_relative_return_pct": daily - med, "current_amount": amount,
            "prior_5d_avg_amount": avg_amount, "amount_recovered": bool(amount_recovered),
            "volume_recovered": bool(volume_recovered), "historical_contraction": contracted,
            "participation_status": participation,
            "current_volume": volume, "prior_20d_avg_amount": amount_trend.get("baseline_20_avg"),
            "prior_20d_avg_volume": volume_trend.get("baseline_20_avg"),
            "volume_comparable": shares_comparable, "amount_current_source_comparable": same_amount,
            "trigger_level": (prior_high if path in {"EARLY_COMPRESSION_BREAKOUT", "EARLY_PARTICIPATION_RECOVERY"} else previous_high
                              if path == "EARLY_FIRST_RECLAIM" else prior_low),
            "structural_invalidation_level": prior_low,
            "falsifier": "BREAK_PRIOR_5_SESSION_LOW_OR_LOSS_OF_IDENTIFIED_PRICE_STRUCTURE",
            "authority": "EARLY_TRIAL_ELIGIBILITY_EVALUATION_ONLY_MASTER_DECIDES"}


def _active_opportunity_classes(row: dict[str, Any], broad_median: float | None = None) -> list[str]:
    """Classify low-cost active-return directions before scarce history validation.

    These are discovery labels only. They do not grant Observation, Trial,
    Confirm, capital, or order authority.
    """
    daily = _num(row.get("change_pct"))
    r60 = _effective_completed_r60(row)
    r20 = _num(row.get("_low_cost_return_20d_pct"))
    r5 = _num(row.get("_low_cost_return_5d_pct"))
    volume_ratio = _num(row.get("volume_ratio"))
    amount = _num(row.get("amount")) or 0
    price = _num(row.get("price"))
    if daily is None or price is None or price <= 0 or amount < MIN_AMOUNT:
        return []
    classes: list[str] = []
    # A positive intraday move is only a discovery clue.  Do not label it as
    # an active startup without an independent low-cost historical context;
    # the object may still remain a structural-change/watch candidate below.
    if daily > 0 and r20 is not None and r60 is not None and (r20 != 0 or r60 != 0) and r60 <= 15 and (volume_ratio is None or volume_ratio >= 1.0):
        classes.append("ACTIVE_STARTUP")
    if daily > 0 and (r20 is not None and r20 <= 0 or r60 is not None and r60 <= 0) and (r5 is None or r5 > 0) and (volume_ratio is None or volume_ratio >= 0.9):
        classes.append("ACTIVE_RECOVERY")
    # A positive medium-term trend may remain an active continuation candidate
    # during a normal intraday pullback; requiring daily > 0 here suppresses
    # precisely the strong-pullback opportunities Discovery is meant to find.
    if daily is not None and daily > 0 and (r20 is not None and r20 > 0 or r60 is not None and r60 > 0) and (r5 is None or r5 >= 0) and daily <= 3.0:
        classes.append("ACTIVE_CONTINUATION")
    # Preserve active-return candidates during a controlled pullback.
    if daily is not None and daily <= 0 and r20 is not None and r20 > 0 and r60 is not None and r60 > 0 and (r5 is None or r5 >= -3.0):
        classes.append("ACTIVE_PULLBACK")
    broad_median = broad_median if broad_median is not None else _num(row.get("_broad_return_median_pct"))
    # Relative strength is a discovery clue, not diffusion by itself.  Keep
    # NEW_RELATIVE_DIVERGENCE available for low-history candidates, but require
    # independent historical context before assigning the stronger path label.
    if daily is not None and broad_median is not None and daily - broad_median >= RELATIVE_DIVERGENCE_PCT and (
        row.get("_low_cost_history_status") == "CACHED"
        or (r20 is not None and r20 != 0)
        or (r60 is not None and r60 != 0)
    ):
        classes.append("ACTIVE_ROTATION_DIFFUSION")
    return classes


def _information_classes(row: dict[str, Any], broad_median: float | None) -> list[str]:
    """Cheap evidence-acquisition classes. They are not trade/capital rankings."""
    if (_num(row.get("amount")) or 0) < MIN_AMOUNT or (_num(row.get("price")) or 0) <= 0:
        return []
    r60 = _effective_completed_r60(row)
    r20 = _num(row.get("_low_cost_return_20d_pct"))
    r5 = _num(row.get("_low_cost_return_5d_pct"))
    # Keep the traded price in the packet, but not as directional evidence
    # when official sources establish this exact local-only market event.
    if (row.get("_product_evidence_guard") or {}).get("status") == "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED":
        row = {**row, "change_pct": None}
    daily = _num(row.get("change_pct"))
    vr = _num(row.get("volume_ratio"))
    classes: list[str] = list(_active_opportunity_classes(row, broad_median))
    # Explicit low-cost path labels keep continuation and recovery in separate
    # discovery competitions without introducing a composite score.
    if "ACTIVE_CONTINUATION" in classes:
        classes.append("CONTINUATION_PATH")
    if "ACTIVE_RECOVERY" in classes:
        classes.append("RECOVERY_PATH")
    if "ACTIVE_ROTATION_DIFFUSION" in classes:
        classes.append("ROTATION_DIFFUSION_PATH")
    if daily is not None and broad_median is not None and daily - broad_median >= RELATIVE_DIVERGENCE_PCT:
        classes.append("NEW_RELATIVE_DIVERGENCE")
    if daily is not None and daily > 0 and (r60 is None or r60 < 15):
        classes.append("STRUCTURAL_CHANGE")
    if r60 is not None and r60 <= 0 and daily is not None and daily > 0 and (vr is None or vr >= 1.0):
        if "STRUCTURAL_CHANGE" not in classes:
            classes.append("STRUCTURAL_CHANGE")
    if r60 is not None and r60 > 0:
        classes.append("PERSISTENT_STRUCTURE")
    if r60 is None and daily is not None and broad_median is not None and daily - broad_median >= RELATIVE_DIVERGENCE_PCT:
        classes.append("SHORT_HISTORY_CURRENT_CHANGE")
    if row.get("_external_driver_triggers"):
        classes.append("EXTERNAL_DRIVER_TRIGGER")
    research = _research_pullback_evidence(row, broad_median)
    if research:
        classes.extend([research["path"], "ACTIVE_PULLBACK" if research["path"] == "MEDIUM_REPAIR_PULLBACK" else "ACTIVE_RECOVERY"])
    elif (row.get("_dated_repair_lead") or {}).get("status") == "DATED_VALIDATION_LEAD_ONLY":
        classes.append("HISTORICAL_REPAIR_LEAD")
    # Uncached objects may compete on genuine intraday rejection of lows, not
    # on being positive or negative. This is a validation lead, never admission.
    if (not classes and not row.get("_pit_completed_features")
            and (row.get("_discovery_quote_time") or {}).get("status") == "DIRECTIONAL_ELIGIBLE"
            and not row.get("_product_evidence_guard")):
        price, opening, low, previous = (_num(row.get(k)) for k in ("price", "open", "low", "prev_close"))
        if None not in (price, opening, low, previous) and 0 < low < opening <= price and previous > 0:
            classes.append("UNCACHED_STRUCTURE_PROBE")
    return list(dict.fromkeys(classes))


def _potential_families(row: dict[str, Any]) -> list[str]:
    """Compatibility view for history-state alignment; scheduling uses information classes."""
    r60 = _effective_completed_r60(row)
    daily = _num(row.get("change_pct"))
    vr = _num(row.get("volume_ratio"))
    families = []
    if (_num(row.get("amount")) or 0) < MIN_AMOUNT or (_num(row.get("price")) or 0) <= 0:
        return families
    if r60 is not None and r60 > 0:
        families.append("PERSISTENT_TREND")
    if daily is not None and daily > 0 and (r60 is None or r60 < 15):
        families.append("TREND_CHANGE")
    if r60 is not None and r60 <= 0 and daily is not None and daily > 0 and (vr is None or vr >= 1.0):
        families.append("RECOVERY_BREAKOUT")
    return families


def _exposure_key(row: dict[str, Any]) -> str:
    """Cheap clone control: normalize the economic label without a new security master."""
    tracking = row.get("_verified_tracking_index") or {}
    if tracking.get("id") and tracking.get("source"):
        return "TRACKING_INDEX:" + str(tracking["id"]).strip().upper()
    name = "".join(str(row.get("name") or "").upper().split())
    for marker in ("ETF", "LOF"):
        pos = name.find(marker)
        if pos >= 0:
            return name[:pos + len(marker)]
    return name or str(row.get("code") or "")


def _current_bound_5d_return(row):
    proof = row.get("_pit_completed_features") or {}
    if ((row.get("_discovery_quote_time") or {}).get("status") != "DIRECTIONAL_ELIGIBLE"
            or row.get("_product_evidence_guard") or not _opportunity_eligible(row)
            or (_num(row.get("amount")) or 0) < MIN_AMOUNT
            or proof.get("status") not in {"CONFIRMED", "CONFIRMED_PRICE_ONLY"}):
        return None
    anchor, price = _num(proof.get("current_5d_return_anchor_close")), _num(row.get("price"))
    return (price / anchor - 1) * 100 if anchor and anchor > 0 and price and price > 0 else None


def _build_peer_cohort(rows):
    # Only actual bound, comparable price sequences enter the reference set.
    # Even a name-proxy group remains explanatory, never official clone proof.
    return {str(r["code"]): (_exposure_key(r), v)
            for r in rows if r.get("code") and (v := _current_bound_5d_return(r)) is not None}


def _peer_context(row, cohort):
    own = _current_bound_5d_return(row)
    tracking = row.get("_verified_tracking_index") or {}
    label = "SOURCE_BACKED_TRACKING_INDEX" if tracking else "NAME_PROXY_NOT_VERIFIED_SAME_INDEX"
    result = {"peer_return_5d_percentile": None, "peer_comparison_basis": label,
              "peer_sample_count": 0, "broad_feature_cohort_return_5d_percentile": None,
              "broad_feature_cohort_sample_count": 0,
              "peer_comparison_semantic": "EXPLANATORY_CURRENT_PLUS_FOUR_PRIOR_SESSIONS_NOT_QUALIFICATION"}
    if own is None:
        return result
    code = str(row.get("code") or "")
    group = _exposure_key(row)
    # Rechecked provider history can replace this object's cheaper prior
    # feature (or add it) without counting a duplicate in the frozen cohort.
    others = [(name, val) for k, (name, val) in cohort.items() if k != code]
    broad = [v for _, v in others] + [own]
    peers = [v for name, v in others if name == group] + [own]
    result.update(broad_feature_cohort_sample_count=len(broad), peer_sample_count=len(peers))
    if len(broad) > 1:
        result["broad_feature_cohort_return_5d_percentile"] = round(100 * sum(v <= own for v in broad)/len(broad), 2)
    if len(peers) > 1:
        result["peer_return_5d_percentile"] = round(100 * sum(v <= own for v in peers)/len(peers), 2)
    return result


def _path_evidence_priority(row):
    # A verified setup takes priority over a matching path label alone.
    # No return/volatility score, no forced sector quota. The remaining
    # ties retain the existing novelty and deterministic pulse rotation.
    evidence = _active_early_evidence(row)
    if evidence:
        return ("0" if evidence.get("participation_status") == "FULL_DAY_BASELINE_REACHED" else "1",
                evidence["path"])
    lead = _price_bridge_validation_lead(row)
    if lead:
        return ("2", lead["path"])
    return ("3", "")


def _apply_discovery_product_evidence(row: dict[str, Any], products: dict, market_date: str) -> dict[str, Any]:
    """Identify a quote's economic scope without changing the raw market fact."""
    product = products.get(str(row.get("code") or ""))
    if not product or not product.get("source"):
        return row
    if str(product.get("effective_from") or "") > market_date:
        return row
    tagged = dict(row)
    tracking = product.get("tracking_index") or {}
    if (tracking.get("id") and tracking.get("source") and tracking.get("effective_from")
            and str(tracking["effective_from"]) <= market_date):
        tagged["_verified_tracking_index"] = {k: tracking[k] for k in ("id", "source", "effective_from")}
    # Official product exposure and a dated, object-specific economic review
    # are the inputs. No fixed product-category/return threshold or symbol
    # whitelist: a verified independent current repricing hypothesis can
    # return a reviewed object to the same bounded competition on any node.
    if product.get("economic_exposure") == "CASH_MANAGEMENT":
        tagged["_product_evidence_guard"] = {
            "status": "CASH_MANAGEMENT_PRODUCT",
            "source": product["source"],
            "economic_exposure": "CASH_MANAGEMENT",
        }
        return tagged
    review = product.get("economic_swing_review") or {}
    requires_swing = (
        product.get("economic_exposure") == "SHORT_FINANCING_CARRY"
        or (review.get("requires_independent_swing_evidence") is True
            and bool(str(review.get("basis") or "").strip())
            and bool(str(review.get("review_market_date") or "").strip())
            and str(review["review_market_date"]) <= market_date)
    )
    if requires_swing:
        swing = product.get("independent_swing_evidence") or {}
        if not (swing.get("market_date") == market_date and
                all(str(swing.get(key) or "").strip() for key in ("source", "hypothesis", "falsifier"))):
            tagged["_product_evidence_guard"] = {
                "status": "CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE",
                "source": product["source"],
                "economic_exposure": product.get("economic_exposure"),
            }
            if review:
                tagged["_product_evidence_guard"]["economic_swing_review"] = review
        elif review:
            tagged["_economic_opportunity_evidence"] = {
                "economic_exposure": product.get("economic_exposure"),
                "product_source": product["source"],
                "economic_swing_review": review,
                "independent_swing_evidence": swing,
            }
    for event in product.get("cross_market_events") or []:
        if (
            event.get("market_date") == market_date
            and event.get("underlying_session") == "CLOSED"
            and event.get("primary_market") == "SUBSCRIPTION_REDEMPTION_SUSPENDED"
            and event.get("issuer_premium_alert") is True
            and all(event.get(key) for key in ("market_calendar_source", "primary_market_source", "premium_alert_source"))
        ):
            if (tagged.get("_product_evidence_guard") or {}).get("status") == "CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE":
                tagged["_product_evidence_guard"]["cross_market_price_status"] = "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED"
                break
            tagged["_product_evidence_guard"] = {
                "status": "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED",
                "market_date": market_date,
                "market_calendar_source": event["market_calendar_source"],
                "primary_market_source": event["primary_market_source"],
                "premium_alert_source": event["premium_alert_source"],
            }
            break
    return tagged


def _opportunity_eligible(row: dict[str, Any]) -> bool:
    """Cheap economic gate before scarce history work; never grants trade authority."""
    if (row.get("_product_evidence_guard") or {}).get("status") in {"CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE", "CASH_MANAGEMENT_PRODUCT"}:
        return False
    name = "".join(str(row.get("name") or "").upper().split())
    # Cash-management ETFs are designed to preserve near-cash value rather than
    # express a swing-price hypothesis. This narrow semantic exclusion is
    # intentionally not generalized to bond/fixed-income asset classes.
    cash_management_markers = ("货币ETF", "保证金ETF", "快线ETF", "快钱ETF")
    if any(marker.upper() in name for marker in cash_management_markers):
        return False
    return True


def _research_row(row: dict[str, Any]) -> dict[str, Any]:
    """Economic identity and honest data limits; never capital/trade eligibility."""
    tagged = dict(row)
    guard = row.get("_product_evidence_guard") or {}
    name = "".join(str(row.get("name") or "").upper().split())
    # Cash management is not an active price opportunity. A verified bond/credit
    # product is not excluded as a class; a recorded pure-carry review is
    # evidence about its economic hypothesis, not a volatility cut-off.
    cash = guard.get("status") == "CASH_MANAGEMENT_PRODUCT" or any(
        term in name for term in ("货币ETF", "货币A", "货币B", "保证金", "快线ETF", "快钱ETF")
    )
    carry = guard.get("status") == "CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE"
    tagged["_research_economic_eligible"] = not (cash or carry)
    tagged["_research_economic_reason"] = (
        "CASH_MANAGEMENT_ECONOMIC_ROLE" if cash else
        "DOCUMENTED_CARRY_NO_CURRENT_REPRICING_HYPOTHESIS" if carry else
        "PRICE_OPPORTUNITY_RESEARCH_SCOPE"
    )
    exposure = _exposure_key(row)
    if not exposure.startswith("TRACKING_INDEX:"):
        # Full provider names often prepend the fund manager while short
        # names append it. Normalize only known issuer prefixes before the
        # explicit ETF marker; this is still a proxy, not index verification.
        issuers = ("国联安","汇添富","华泰柏瑞","天弘","易方达","华夏","南方","广发","富国",
                   "嘉实","博时","鹏华","工银","建信","交银","招商","华安","国泰","银华",
                   "景顺长城","景顺","华宝","华富","华商","华泰","申万菱信","申万","中银",
                   "中金","万家","平安","大成","永赢","泰康","东方红","东方","中欧","海富通",
                   "国投瑞银","中信保诚","民生加银","兴证全球","国联","长城","长盛","国寿安保",
                   "西部利得","方正富邦","摩根","浦银安盛","东财","金鹰","财通","浙商","诺安",
                   "宝盈","融通","信达澳亚","华润元大","中邮","泓德","鹏扬","长信","光大保德信")
        for issuer in sorted(issuers, key=len, reverse=True):
            if exposure.startswith(issuer) and len(exposure)>len(issuer)+3:
                exposure=exposure[len(issuer):]
                break
        exposure=exposure.replace("交易型开放式指数证券投资基金","ETF")
        if exposure.endswith("主题ETF"):
            exposure=exposure[:-5]+"ETF"
    tagged["exposure_key"] = exposure
    tagged["exposure_key_basis"] = "SOURCE_BACKED_TRACKING_INDEX" if exposure.startswith("TRACKING_INDEX:") else "NORMALIZED_NAME_PROXY_NOT_OFFICIAL_INDEX"
    return tagged


def _research_candidate(row, obj, highlight, managed_codes):
    """Project a research highlight, never a purchase/Observation qualification."""
    code = str(row["code"])
    proof = row.get("_pit_completed_features") or {}
    status = proof.get("status")
    history_status = ("READY" if status == "CONFIRMED" and proof.get("sample_count", 0) >= MIN_HISTORY
                      else "PRICE_ONLY" if status == "CONFIRMED_PRICE_ONLY"
                      else "SHORT_HISTORY_LIMITED" if status == "CONFIRMED" else "UNAVAILABLE")
    features = obj.get("features") or {}
    paths = obj.get("paths") or []
    main_path = highlight.get("path") or (paths[0].get("path") if paths and isinstance(paths[0], dict) else None)
    spot = {k: row.get(k) for k in (
        "price", "change_pct", "amount", "volume", "amplitude_pct", "turnover_pct",
        "volume_ratio", "high", "low", "open", "prev_close", "provider_timestamp",
        "return_60d_pct", "return_ytd_pct",
    )}
    spot["quote_time_evidence"] = row.get("_discovery_quote_time") or {}
    return {
        "code": code, "name": str(row.get("name") or code),
        "display_name": f'{row.get("name") or code}（{code}）',
        "object_role": "DISCOVERY",
        "category": "DISCOVERY_RESEARCH_INPUT",
        "eligibility": "DISCOVERY_RESEARCH_EVIDENCE",
        "recommendation_status": "DISCOVERY_EVIDENCE_ONLY",
        "discovery_semantic": "NODE_LOCAL_ACTIVE_RETURN_RESEARCH_INPUT",
        "opportunity_path": main_path,
        "path_evidence": paths,
        "active_return_paths": [p.get("path") for p in paths if isinstance(p, dict) and p.get("path")],
        "research_priority": {k: highlight.get(k) for k in ("path", "horizon", "selection_reason", "path_learning", "path_comparison_basis", "path_comparison_values") if highlight.get(k) is not None},
        "research_features": features,
        "completed_session_features": proof,
        "data_availability": history_status,
        "historical_context": {"status": history_status, "as_of": proof.get("end_date"), "sample_count": proof.get("sample_count", 0), "provider": proof.get("provider")},
        "discovery_spot": spot,
        "exposure_key": row.get("exposure_key"),
        "price_evidence": row.get("_product_evidence_guard") or {},
        "external_driver_evidence": features.get("external_driver_evidence") or [],
        "management_identity": "MANAGED" if code in managed_codes else None,
        "auto_promote_to_observation": False, "trade_signal": None,
        "trial_confirm_permission": False, "decision_output_generated": False,
        "decision_boundary": "潜在主动收益研究证据，不是交易资格或建议。正式机会、风险、执行和资本决议由MASTER独立判断。",
    }


def _research_inputs(rows):
    return [_research_row(row) for row in rows if str(row.get("code") or "")]


def _theme_audit_tags(row: dict[str, Any]) -> list[str]:
    """Read-only broad-universe theme hints for coverage auditing.

    These tags never qualify a candidate, grant a state, or create a trade
    action. They expose whether a theme family was present in the broad
    universe before bounded history validation.
    """
    text = "".join(str(row.get(key) or "") for key in ("code", "name", "provider_name")).upper()
    tags: list[str] = []
    if "创业板" in text and ("算力" in text or "人工智能" in text or "AI" in text):
        tags.append("创业板算力_AI")
    if "算力" in text:
        tags.append("算力")
    if "人工智能" in text or "AI" in text:
        tags.append("人工智能")
    if "云计算" in text or "数据中心" in text:
        tags.append("云计算_数据中心")
    if "通信" in text:
        tags.append("通信")
    if "半导体设备" in text:
        tags.append("半导体设备")
    return sorted(set(tags))


# Explicit lane order is an evidence-acquisition schedule, never a score.
# All active lanes compete; persistent structure alone is still baseline.
_VALIDATION_PATHS = (
    ("ACTIVE_RECOVERY", "RECOVERY"),
    ("ACTIVE_PULLBACK", "PULLBACK"),
    ("ACTIVE_STARTUP", "STARTUP"),
    ("ACTIVE_CONTINUATION", "CONTINUATION"),
    ("ACTIVE_ROTATION_DIFFUSION", "ROTATION_DIFFUSION"),
    ("EXTERNAL_DRIVER_TRIGGER", "EXTERNAL_DRIVER"),
    ("NEW_RELATIVE_DIVERGENCE", "RELATIVE_DIVERGENCE"),
    ("STRUCTURAL_CHANGE", "STRUCTURAL_CHANGE"),
    ("SHORT_HISTORY_CURRENT_CHANGE", "SHORT_HISTORY_CURRENT_CHANGE"),
    ("HISTORICAL_REPAIR_LEAD", "RECOVERY_LEAD"),
    ("UNCACHED_STRUCTURE_PROBE", "STRUCTURE_PROBE"),
)


def _validation_lane(classes: set[str]) -> str:
    return next((lane for path, lane in _VALIDATION_PATHS if path in classes), "BASELINE_EXPLORATION")


def _interleave_validation_rows(
    rows: list[dict[str, Any]], market_date: str, pulse_slot: int | None,
    unvalidated_codes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Interleave active evidence lanes and independent exposure proxies.

    Advance one member per non-empty lane before a second turn. In each wave,
    compare independent exposure proxies first; repeat exposures only after
    alternatives have competed. Baseline is fallback, not a reserved budget.
    Within equivalent path signatures prefer unseen-history challengers; this
    consumes the same validation seat as a cache hit. Stable pulse rotation
    applies only inside equivalence classes, not across stronger paths.
    """
    unseen = unvalidated_codes or set()
    by_lane: dict[str, dict[tuple[Any, ...], list[dict[str, Any]]]] = {}
    for item in rows:
        classes = set(item.get("_discovery_information_classes") or [])
        lane = _validation_lane(classes)
        item = {**item, "_validation_competition_lane": lane}
        signature = tuple(0 if path in classes else 1 for path, _ in _VALIDATION_PATHS)
        # Novelty is an explicit tie-break only between equivalent evidence.
        key = (signature, _path_evidence_priority(item)[0], 0 if item.get("code") in unseen else 1)
        by_lane.setdefault(lane, {}).setdefault(key, []).append(item)
    lanes = [lane for _, lane in _VALIDATION_PATHS if lane in by_lane]
    if "BASELINE_EXPLORATION" in by_lane:
        lanes.append("BASELINE_EXPLORATION")
    # Rotate the starting active lane, not baseline. Same bound pulse is
    # reproducible; a repeatedly dominant lane cannot get the first seat by
    # its spelling or a permanently fixed cursor.
    active_count = len(lanes) - int("BASELINE_EXPLORATION" in lanes)
    if pulse_slot is not None and active_count > 1:
        offset = int(pulse_slot) % active_count
        lanes[:active_count] = lanes[offset:active_count] + lanes[:offset]
    buckets: dict[str, list[dict[str, Any]]] = {}
    for lane in lanes:
        bucket = []
        for key in sorted(by_lane[lane]):
            group = sorted(by_lane[lane][key], key=lambda item: hashlib.sha256(
                f"{market_date}|ACTIVE_RETURN_PATH_QUEUE|{item.get('code')}".encode()
            ).hexdigest())
            if pulse_slot is not None and len(group) > 1:
                offset = int(pulse_slot) % len(group)
                group = group[offset:] + group[:offset]
            bucket.extend(group)
        buckets[lane] = bucket

    queue: list[dict[str, Any]] = []
    used_exposure: set[str] = set()
    while any(buckets.values()):
        progressed = False
        # An independent active hypothesis competes before a baseline one,
        # but a repeated active exposure does not suppress a new exposure.
        active = lanes[:active_count]
        fallback = lanes[active_count:]
        for lane_set in (active, fallback):
            if lane_set is fallback and any(
                _exposure_key(item) not in used_exposure
                for lane in active for item in buckets[lane]
            ):
                continue
            for lane in lane_set:
                bucket = buckets[lane]
                index = next((i for i, item in enumerate(bucket)
                              if _exposure_key(item) not in used_exposure), None)
                if index is None:
                    continue
                item = bucket.pop(index)
                queue.append(item)
                used_exposure.add(_exposure_key(item))
                progressed = True
        if not progressed:
            used_exposure.clear()
    for position, item in enumerate(queue, 1):
        item["_queue_position"] = position
        item["_queue_competition_bucket"] = "UNIFIED_OPPORTUNITY_RANKING"
        item["_unified_opportunity_rank"] = position
    return queue


def _bounded_prefilter(rows: list[dict[str, Any]], held_codes: set[str] | None = None, market_date: str = "", pulse_slot: int | None = None, unvalidated_codes: set[str] | None = None) -> list[dict[str, Any]]:
    """Build the full-market low-cost opportunity validation queue."""
    del held_codes
    broad_median = _broad_return_median(rows)
    queue: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for row in rows:
        code = str(row.get("code") or "")
        if not code or code in seen_codes or not _opportunity_eligible(row):
            continue
        # A new opportunity validation seat requires the existing cheap
        # economic/quote threshold to be evidenced; held review remains
        # independently appended from the full broad universe below.
        if (_num(row.get("price")) or 0) <= 0 or (_num(row.get("amount")) or 0) < MIN_AMOUNT:
            continue
        seen_codes.add(code)
        tagged = dict(row)
        tagged["_discovery_information_classes"] = _information_classes(row, broad_median)
        tagged["_broad_return_median_pct"] = broad_median
        tagged["_queue_priority_reason"] = (
            "BASELINE_COVERAGE_ROTATION"
            if not tagged["_discovery_information_classes"]
            else "FULL_MARKET_UNIFIED_RANKING"
        )
        queue.append(tagged)
    return _interleave_validation_rows(queue, market_date, pulse_slot, unvalidated_codes)

def _pullback_history_dates(root: Path, market_date: str, history_end: str) -> list[str]:
    """Require a complete canonical session window, ending before the pulse."""
    try:
        calendar = json.loads((root / "config/market/a_share_trading_calendar_2026.json").read_text(encoding="utf-8"))
        day = datetime.fromisoformat(market_date).date() - timedelta(days=1)
        closed = set(calendar["closed_dates"])
        if market_date > calendar["coverage_end"]:
            return []
        dates = []
        while len(dates) < MIN_HISTORY and day.isoformat() >= calendar["coverage_start"]:
            iso = day.isoformat()
            if day.weekday() < 5 and iso not in closed:
                dates.append(iso)
            day -= timedelta(days=1)
    except (OSError, ValueError, TypeError, KeyError):
        return []
    return dates[::-1] if len(dates) == MIN_HISTORY and dates[0] == history_end else []


def _quote_datetime(stamp: Any) -> datetime | None:
    try:
        epoch = _num(stamp)
        if epoch is not None:
            return datetime.fromtimestamp(epoch / 1000 if epoch >= 10**12 else epoch, BEIJING)
        result = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return result.astimezone(BEIJING) if result.tzinfo else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def _corroborate_broad_close_source(broad, verified_rows, snapshot):
    """Check independent same-source regular-session close fields before overlay.

    Only a canonical PASS close with at least one matching direct Tencent ETF
    and no conflicting comparable core field can corroborate late broad
    session-reference semantics. This is not an executable price claim.
    """
    if (str(snapshot.get("node") or "").lower() not in {"close", "1500"}
            or snapshot.get("planned_time") != "15:00" or snapshot.get("quality_status") != "PASS"):
        return {"matched": 0, "conflicts": [], "confirmed": False}
    by_code = {str(r.get("code") or ""): r for r in broad}
    matched, conflicts = [], []
    fields = (("price","close"),("open","open"),("high","high"),("low","low"),
              ("volume","volume"),("amount","amount"),("prev_close","prev_close"))
    for core in verified_rows or []:
        code = str(core.get("code") or core.get("symbol") or "")
        row = by_code.get(code) or {}
        if ((core.get("provider_used") or core.get("provider")) != "tencent_qq"
                or not risk_quote_evidence(core, snapshot).get("eligible")
                or row.get("broad_quote_source") != "TENCENT_QQ"
                or row.get("provider_symbol") != core.get("provider_symbol")
                or row.get("tradable") is not True):
            continue
        pairs = [(_num(row.get(a)),_num(core.get(b))) for a,b in fields]
        if any(x is None or y is None for x,y in pairs):
            continue
        if all(x == y for x,y in pairs):
            matched.append(code)
        else:
            conflicts.append(code)
    return {"matched": len(matched), "matched_codes": matched,
            "conflicts": conflicts, "confirmed": bool(matched and not conflicts)}


def _discovery_quote_time_evidence(row: dict[str, Any], market_date: str,
                                   snapshot: dict[str, Any], observed: datetime,
                                   fresh_max_age_seconds: int = 900) -> dict[str, Any]:
    """Separate fresh directional evidence from provider observation-only prices."""
    stamp = _quote_datetime(row.get("provider_timestamp"))
    def result(status, reason, effective=None):
        return {"status": status, "reason": reason,
                "provider_observed_quote_time_beijing": stamp.isoformat() if stamp else "",
                "effective_market_time_beijing": effective.isoformat() if effective else ""}
    verified = row.get("_verified_spot_row")
    if isinstance(verified, dict):
        proof = risk_quote_evidence(verified, snapshot, fresh_max_age_seconds=fresh_max_age_seconds)
        if proof.get("eligible"):
            return result("DIRECTIONAL_ELIGIBLE", proof["reason"], _quote_datetime(proof["effective_as_of"]))
        # Opening auction evidence can be useful for Discovery only, not an
        # executable trade price or fixed-ratio peak.
        if (snapshot.get("node") == "auction" and str(verified.get("quality_status")).upper() == "PASS"
                and stamp and stamp <= observed and stamp.date().isoformat() == market_date
                and clock_time(9,15) <= stamp.time() < clock_time(9,30)
                and verified.get("tradable") is not False):
            return result("DIRECTIONAL_ELIGIBLE", "VERIFIED_AUCTION_REFERENCE", stamp)
        return result("REFERENCE_ONLY", proof["reason"])
    if not stamp or stamp.date().isoformat() != market_date or stamp > observed:
        return result("REFERENCE_ONLY", "QUOTE_TIME_MISSING_WRONG_DATE_OR_FUTURE")
    if row.get("tradable") is False or str(row.get("trading_status") or "").upper() in {"HALTED", "SUSPENDED"}:
        return result("REFERENCE_ONLY", "NON_TRADABLE_QUOTE")
    phase = str(snapshot.get("market_phase") or "").upper()
    node = str(snapshot.get("node") or "").lower()
    if node in {"1130", "midday"} or phase == "MIDDAY_BREAK":
        morning_end = stamp.replace(hour=11, minute=30, second=0, microsecond=0)
        if clock_time(9,30) <= stamp.time() <= clock_time(11,30) and (morning_end-stamp).total_seconds() <= fresh_max_age_seconds:
            return result("DIRECTIONAL_ELIGIBLE", "VERIFIED_MORNING_REFERENCE", stamp)
        return result("REFERENCE_ONLY", "MIDDAY_EFFECTIVE_MARKET_TIME_UNVERIFIED")
    if node in {"close", "1500"}:
        if stamp.time() == clock_time(15,0):
            return result("DIRECTIONAL_ELIGIBLE", "EXACT_SESSION_CLOSE_REFERENCE", stamp)
        # The same direct Tencent regular-session OHLCV snapshot has the
        # same close contract as the core producer, but only inside the
        # verified close capture window. Never pretend observation is a trade.
        close = _quote_datetime(snapshot.get("effective_market_time_beijing"))
        captured = _quote_datetime(snapshot.get("captured_at_beijing"))
        receipt = _quote_datetime(row.get("broad_provider_observed_at_beijing"))
        grace = (snapshot.get("runtime") or {}).get("close_grace_seconds")
        price, opening, high, low, volume, amount, previous = (
            _num(row.get(k)) for k in ("price", "open", "high", "low", "volume", "amount", "prev_close"))
        expected_symbol = ("sh" if row.get("market_id") == 1 else "sz") + str(row.get("code") or "")
        direct_close = (snapshot.get("planned_time") == "15:00"
                and str(snapshot.get("quality_status") or "").upper() == "PASS"
                and close and close.time() == clock_time(15,0) and close.date().isoformat() == market_date
                and captured and receipt and captured.date().isoformat() == receipt.date().isoformat() == market_date
                and close <= captured <= receipt <= observed
                and close <= stamp <= receipt
                and row.get("broad_quote_source") == "TENCENT_QQ"
                and row.get("provider_symbol") == expected_symbol and row.get("tradable") is True
                and None not in (price, opening, high, low, volume, amount, previous)
                and 0 < low <= min(price, opening) <= max(price, opening) <= high
                and previous > 0 and volume > 0 and amount > 0)
        if (direct_close and phase == "POST_CLOSE_GRACE" and isinstance(grace, (int, float)) and grace > 0
                and receipt <= close + timedelta(seconds=grace)
                and (receipt - stamp).total_seconds() <= fresh_max_age_seconds):
            return result("DIRECTIONAL_ELIGIBLE", "DIRECT_TENCENT_SESSION_CLOSE_REFERENCE", close)
        if (direct_close and phase in {"POST_CLOSE_GRACE", "OUTSIDE_SESSION"}
                and (row.get("_broad_close_source_corroboration") or {}).get("confirmed") is True):
            # Completed-session reference does not age into a fake trade.
            # The core producer's independently verified same-provider close
            # and exact pre-overlay OHLCV agreement establish source semantics.
            return result("DIRECTIONAL_ELIGIBLE", "DIRECT_TENCENT_CORROBORATED_LATE_CLOSE_REFERENCE", close)
        retained = row.get("_retained_same_day_close_reference") or {}
        if (close and close.date().isoformat() == market_date and close.time() == clock_time(15,0)
                and close <= stamp <= observed and row.get("broad_quote_source") == "TENCENT_QQ"
                and row.get("provider_symbol") == expected_symbol and row.get("tradable") is True
                and retained.get("date") == market_date and retained.get("_provider") == "tencent_qq_verified_close_reference"
                and retained.get("effective_market_time_beijing") == close.isoformat()
                and all(_num(row.get(src)) is not None and _num(row.get(src)) == _num(retained.get(dst))
                        for src,dst in (("price","close"),("open","open"),("high","high"),("low","low"),("volume","volume"),("amount","amount"),("prev_close","prev_close")))):
            return result("DIRECTIONAL_ELIGIBLE", "RETAINED_VERIFIED_COMPLETED_CLOSE_REFERENCE", close)
        return result("REFERENCE_ONLY", "CLOSE_EFFECTIVE_MARKET_TIME_UNVERIFIED")
    valid_time = (clock_time(9,30) <= stamp.time() <= clock_time(11,30)
                  or clock_time(13,0) <= stamp.time() <= clock_time(15,0)
                  or (node == "auction" and clock_time(9,15) <= stamp.time() < clock_time(9,30)))
    if valid_time and (observed-stamp).total_seconds() <= fresh_max_age_seconds:
        return result("DIRECTIONAL_ELIGIBLE", "SAME_DAY_SESSION_QUOTE", stamp)
    return result("REFERENCE_ONLY", "OUTSIDE_ACTIVE_SESSION_OR_STALE")


def _retain_midday_research_references(root, rows, previous, snapshot, market_date, observed,
                                       fresh_max_age_seconds=900):
    """Retain only proven, still-fresh morning prices for research, never execution.

    The new provider's post-break timestamp is not proof of a morning trade.
    Do not pair its price or volume with an older timestamp. The previous
    published artifact and its daily archive must agree on the original price
    and evidence before a reference can be reused.
    """
    if (str(snapshot.get("node") or "").lower() not in {"1130", "midday"}
            and str(snapshot.get("market_phase") or "").upper() != "MIDDAY_BREAK"):
        return rows, 0
    if not isinstance(previous, dict) or previous.get("market_date") != market_date:
        return rows, 0
    trace = (previous.get("discovery") or {}).get("research_trace") or {}
    identity = str(previous.get("source_snapshot_identity") or "")
    path = str(previous.get("latest_snapshot") or "")
    if not identity or not path or Path(path).parent != Path("data/market/snapshots") or Path(path).suffix != ".json":
        return rows, 0
    cutoff = _quote_datetime(snapshot.get("captured_at_beijing"))
    formed = _quote_datetime(previous.get("generated_at_beijing"))
    current_identity = maintenance.digest(snapshot)
    if not cutoff or not formed or cutoff > observed or formed > observed or (identity != current_identity and formed > cutoff):
        return rows, 0
    old_snapshot = maintenance.read(root / path, {})
    if old_snapshot.get("market_date") != market_date or maintenance.digest(old_snapshot) != identity:
        return rows, 0
    try:
        archived = maintenance.archive(root, market_date).get("research_trace") or {}
    except (OSError, ValueError, TypeError):
        return rows, 0
    if identity not in (archived.get("nodes") or {}):
        return rows, 0
    prior = {str(x.get("code") or ""): x for x in trace.get("objects") or [] if isinstance(x, dict)}
    archived_objects = archived.get("objects") or {}
    verified_sources = {path: identity}
    result, retained = [], 0
    for row in rows:
        proof = row.get("_discovery_quote_time") or {}
        if (proof.get("status") != "REFERENCE_ONLY"
                or proof.get("reason") not in {"MIDDAY_EFFECTIVE_MARKET_TIME_UNVERIFIED", "QUOTE_TIME_NOT_QUALIFIED"}
                or row.get("tradable") is False
                or str(row.get("trading_status") or "").upper() in {"HALTED", "SUSPENDED"}
                or (row.get("_verified_spot_row") or {}).get("tradable") is False):
            result.append(row)
            continue
        code = str(row.get("code") or "")
        old = prior.get(code) or {}
        saved = (archived_objects.get(code) or {}).get("latest") or {}
        old_proof = old.get("quote_time_evidence") or {}
        features = saved.get("features") or {}
        price, prev = _num(old.get("price")), _num(row.get("prev_close"))
        at = _quote_datetime(old_proof.get("effective_market_time_beijing"))
        daily = _num(features.get("current_return_1d_pct"))
        ref_path = str(old_proof.get("reference_snapshot_path") or path)
        ref_id = str(old_proof.get("reference_snapshot_identity") or identity)
        if ref_path not in verified_sources:
            if Path(ref_path).parent != Path("data/market/snapshots") or Path(ref_path).suffix != ".json":
                verified_sources[ref_path] = None
            else:
                ref_snapshot = maintenance.read(root / ref_path, {})
                verified_sources[ref_path] = (maintenance.digest(ref_snapshot)
                                             if ref_snapshot.get("market_date") == market_date else None)
        if not (
            saved.get("source_snapshot_identity") == identity
            and saved.get("signal_price") == old.get("price")
            and saved.get("quote_time_evidence") == old_proof
            and old_proof.get("status") == "DIRECTIONAL_ELIGIBLE"
            and features.get("current_observation_eligible") is True
            and features.get("current_price") == price
            and features.get("current_effective_time") == old_proof.get("effective_market_time_beijing")
            and price is not None and price > 0 and prev is not None and prev > 0 and daily is not None
            and abs((price / prev - 1) * 100 - daily) <= 0.00001
            and at and at.date().isoformat() == market_date and clock_time(9, 30) <= at.time() <= clock_time(11, 30)
            and 0 <= (cutoff - at).total_seconds() <= fresh_max_age_seconds
            and verified_sources.get(ref_path) == ref_id
        ):
            result.append(row)
            continue
        # Only the original price and its own time survive. In particular,
        # current-node OHLC/volume cannot be presented as the old observation.
        copy = dict(row)
        for key in ("open", "high", "low", "volume", "amount", "amplitude_pct", "turnover_pct",
                    "volume_ratio", "return_60d_pct", "return_ytd_pct", "_verified_spot_row"):
            copy.pop(key, None)
        copy.update(price=price, change_pct=daily, provider_timestamp=at.isoformat())
        copy["_discovery_quote_time"] = {
            **old_proof, "reason": "RETAINED_VERIFIED_MORNING_RESEARCH_REFERENCE",
            "reference_snapshot_path": ref_path, "reference_snapshot_identity": ref_id,
            "reference_price": price, "research_only": True,
            "current_quote_rejection_reason": proof.get("reason"),
        }
        result.append(copy)
        retained += 1
    return result, retained


def _continuation_pullback_evidence(
    row: dict[str, Any], history: list[dict[str, Any]], market_date: str, dates: list[str]
) -> dict[str, Any] | None:
    """A verified pullback can compete for an existing trend-validation seat."""
    if not dates or row.get("_product_evidence_guard"):
        return None
    change, price, low, prev_close = (_num(row.get(key)) for key in ("change_pct", "price", "low", "prev_close"))
    if change is None or change >= 0 or None in (price, low, prev_close):
        return None
    if not 0 < low <= price < prev_close or (_num(row.get("amount")) or 0) < MIN_AMOUNT:
        return None
    if (spot_return := _num(row.get("return_60d_pct"))) is not None and spot_return <= 0:
        return None
    proof = row.get("_discovery_quote_time") or {}
    if proof and proof.get("status") != "DIRECTIONAL_ELIGIBLE":
        return None
    stamp = proof.get("effective_market_time_beijing") if proof else row.get("_pullback_quote_timestamp", row.get("provider_timestamp"))
    quote_at = _quote_datetime(stamp)
    if not quote_at or quote_at.date().isoformat() != market_date:
        return None
    if not (clock_time(9,30) <= quote_at.time() <= clock_time(11,30)
            or clock_time(13,0) <= quote_at.time() <= clock_time(15,0)):
        return None

    bars = [bar for bar in history if dates[0] <= str(bar.get("date") or "") <= dates[-1]]
    if [bar["date"] for bar in bars] != dates:
        return None
    providers = {bar.get("_provider") for bar in bars}
    if len(providers) != 1 or not next(iter(providers)):
        return None
    closes = [_num(bar.get("close")) for bar in bars]
    if any(close is None or close <= 0 for close in closes) or not math.isclose(closes[-1], prev_close, abs_tol=1e-6):
        return None
    r60 = _ret(closes, 60)
    if not r60 or r60 <= 0 or _ret(closes, 20) <= 0 or _ret(closes, 5) < 0:
        return None
    recent_lows = [_num(bar.get("low")) for bar in bars[-5:]]
    if any(value is None or value <= 0 for value in recent_lows) or low < min(recent_lows):
        return None
    if "PERSISTENT_TREND" not in _state_names(bars):
        return None
    trends = _volume_amount_trend(bars)
    if not all(trends[key]["status"] == "CONFIRMED" and trends[key]["trend"] != "CONTRACTING" for key in ("volume", "amount")):
        return None
    return {
        "source": next(iter(providers)),
        "history_through": dates[-1], "return_start_date": dates[-61],
        "completed_return_60d_pct": r60 * 100,
        "reference_low": min(recent_lows), "intraday_low": low,
        "quote_at_beijing": quote_at.isoformat(timespec="seconds"),
    }


def _compete_for_continuation_seats(
    queue: list[dict[str, Any]], history_by_code: dict[str, list[dict[str, Any]]],
    held_codes: set[str], market_date: str, pulse_slot: int | None, dates: list[str],
) -> list[dict[str, Any]]:
    # Work after the existing global interleaving: adding a lane member before
    # rotation can reorder unrelated lanes. Exchange identities, not capacity.
    seats = [i for i, row in enumerate(queue) if row["code"] not in held_codes][:MAX_OPPORTUNITY_HISTORY_SUCCESS_BUDGET]
    if not dates or not any(queue[i]["_validation_competition_lane"] == "CONTINUATION" for i in seats):
        return queue
    seat_indices = set(seats)

    def tie_break(row: dict[str, Any]) -> str:
        return hashlib.sha256(f"{market_date}|{pulse_slot}|CONTINUATION_VALIDATION_ONLY|{row['code']}".encode()).hexdigest()

    challengers = []
    for i, row in enumerate(queue):
        if i in seat_indices or row["code"] in held_codes or row["_validation_competition_lane"] != "BASELINE_EXPLORATION":
            continue
        history = history_by_code.get(row["code"])
        if history and _continuation_pullback_evidence(row, history, market_date, dates):
            challengers.append((tie_break(row), i))
    queue = list(queue)
    for i in seats:
        incumbent = queue[i]
        if incumbent["_validation_competition_lane"] != "CONTINUATION":
            continue
        occupied_elsewhere = {_exposure_key(queue[k]) for k in seats if k != i}
        rival = min((
            (key, j) for key, j in challengers
            if _exposure_key(queue[j]) == _exposure_key(incumbent)
            or _exposure_key(queue[j]) not in occupied_elsewhere
        ), default=None)
        if rival is None or rival[0] >= tie_break(incumbent):
            continue
        _, j = rival
        challengers.remove(rival)
        challenger = queue[j]
        queue[i] = {**challenger, "_validation_competition_lane": "PULLBACK",
                    "_queue_position": incumbent["_queue_position"],
                    "_unified_opportunity_rank": incumbent["_unified_opportunity_rank"],
                    "_pullback_displaced_code": incumbent["code"]}
        queue[j] = {**incumbent, "_queue_position": challenger["_queue_position"],
                    "_unified_opportunity_rank": challenger["_unified_opportunity_rank"]}
    return queue


def _select_active_early_extension(queue: list[dict[str, Any]], start: int,
                                   holding_count: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Preserve the original successful base window, then try distinct live leads.

    Only existing unattempted objects with current independently verified
    preconditions can extend the window. No mandatory extra seat, no score.
    """
    prefix, remaining = queue[:start], queue[start:]
    used = {_exposure_key(row) for row in prefix[holding_count:]}
    selected, rest = [], []
    for row in remaining:
        evidence = _active_early_evidence(row) or _price_bridge_validation_lead(row)
        exposure = _exposure_key(row)
        if evidence and exposure not in used and len(selected) < MAX_ACTIVE_EARLY_EXTRA_ATTEMPTS:
            selected.append({**row, "_active_early_extension": True,
                             "_active_early_extension_evidence": evidence,
                             "_base_validation_competition_lane": row.get("_validation_competition_lane"),
                             "_validation_competition_lane": "ACTIVE_EARLY_EXTENSION"})
            used.add(exposure)
        else:
            rest.append(row)
    result = prefix + selected + rest
    for position, row in enumerate(result[holding_count:], 1):
        row["_queue_position"] = position
        row["_unified_opportunity_rank"] = position
    return result, selected


def _management_review_contract(code: str, managed_codes: set[str], held_codes: set[str]) -> dict[str, Any]:
    if code in held_codes:
        role = "HOLDING"
        required = ["CONTINUE_HOLDING", "REDUCE_REVIEW", "EXIT_REVIEW"]
    elif code in managed_codes:
        role = "MANAGED_MONITORING"
        required = ["RETAIN_OBSERVATION", "REMOVE_OBSERVATION", "OPPORTUNITY_REVIEW"]
    else:
        role = "NEW_DISCOVERY"
        required = ["RETAIN_DISCOVERY", "REJECT_NEW_DEPLOYMENT", "TRIAL_ELIGIBILITY_REVIEW"]
    return {
        "object_role": role,
        "direct_conclusion_required": True,
        "conclusion_status": "PENDING_MASTER_DECISION",
        "allowed_conclusions": required,
        "decision_owner": "MASTER_FORMAL_DECISION",
        "decision_boundary": "Discovery supplies object-level evidence and the required conclusion set; only MASTER Formal Decision confirms the final hold, reduce, exit, observation or Trial/Confirm action.",
    }


def _full_history_active_route(
    row: dict[str, Any], info_classes: list[str], state_names: set[str],
) -> str | None:
    r60 = _effective_completed_r60(row)
    if r60 is not None and r60 > 0 and {"PERSISTENT_TREND", "TREND_CHANGE"} & state_names:
        return "TREND_CONTINUATION"
    if "NEW_RELATIVE_DIVERGENCE" in info_classes and (
        {"PERSISTENT_TREND", "TREND_CHANGE", "SHORT_TERM_CHANGE", "RECOVERY_BREAKOUT"} & state_names
    ):
        return "STRUCTURAL_REPAIR_RELATIVE_DIVERGENCE"
    return None


def _formal_admission_basis(
    row: dict[str, Any], completed: list[dict[str, Any]], info_classes: list[str],
    current_states: list[dict[str, Any]], *, volume_trend: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return an explicit admission basis; daily strength alone is only a lead."""
    if len(completed) < MIN_HISTORY:
        return None
    state_names = {str(item.get("state") or "") for item in current_states}
    if volume_trend is None:
        volume_trend = _volume_amount_trend(completed)
    trend_values = [
        (volume_trend.get("volume") or {}).get("trend"),
        (volume_trend.get("amount") or {}).get("trend"),
    ]
    contracted = "CONTRACTING" in trend_values
    active_early = _active_early_evidence(row)
    participation_restored = bool(active_early and active_early.get("path") == "EARLY_PARTICIPATION_RECOVERY")
    route = None if contracted and not participation_restored else _full_history_active_route(row, info_classes, state_names)
    if route:
        status = "ADMITTED"
        discovery_tier = "A"
    elif (not contracted and
          (_research_pullback_evidence(row, _num(row.get("_broad_return_median_pct"))) or {}).get("status") == "INDEPENDENT_EARLY_EVIDENCE"
          and "MEDIUM_REPAIR_PULLBACK" in info_classes):
        route, status, discovery_tier = "MEDIUM_REPAIR_PULLBACK", "OBSERVATION_EARLY", "B"
    elif active_early:
        route, status, discovery_tier = active_early["path"], "OBSERVATION_EARLY", "B"
    elif contracted:
        return None
    elif (
        "EXTERNAL_DRIVER_TRIGGER" in info_classes
        or bool(state_names) and bool(
            {"STRUCTURAL_CHANGE", "NEW_RELATIVE_DIVERGENCE", "SHORT_HISTORY_CURRENT_CHANGE",
             "ACTIVE_RECOVERY", "ACTIVE_CONTINUATION", "ACTIVE_ROTATION_DIFFUSION"}
            & set(info_classes)
        )
        or "ACTIVE_CONTINUATION" in info_classes
        or ("ACTIVE_RECOVERY" in info_classes and _num(row.get("_low_cost_return_5d_pct")) is not None and _num(row.get("_low_cost_return_5d_pct")) > 0)
    ):
        route = "EARLY_OBSERVATION"
        status = "OBSERVATION_EARLY"
        discovery_tier = "B"
    else:
        return None
    return {
        "status": status,
        "route": route,
        "discovery_tier": discovery_tier,
        "required_history": MIN_HISTORY,
        "information_classes": list(info_classes),
        "state_confirmation": sorted(state_names),
        "volume_amount_trend": volume_trend,
        **({"active_early_evidence": active_early} if active_early else {}),
        "rule": "基础门槛通过，且满足趋势延续或独立早期结构证据；单日相对强势不能单独准入。",
    }



def _has_independent_candidate_basis(audit: dict[str, Any]) -> bool:
    """Require non-intraday evidence before entering the formal candidate pool."""
    confirmed_states = set(audit.get("state_confirmation") or [])
    if confirmed_states & {"PERSISTENT_TREND", "TREND_CHANGE", "RECOVERY_BREAKOUT"}:
        return True
    # An A route can now be reflected accurately even when only SHORT_TERM_CHANGE
    # is present. It must not bypass the same independent-evidence veto.
    return (audit.get("gate_status") == "ACCEPTED_SHORT_HISTORY_EVALUATION_INPUT"
            or (audit.get("gate_status") == "ACCEPTED_EARLY_OBSERVATION_INPUT"
                 and any((audit.get(key) or {}).get("status") == "INDEPENDENT_EARLY_EVIDENCE"
                         for key in ("research_path_evidence", "active_early_evidence"))))


def _candidate_gate_audit(
    row: dict[str, Any],
    history: list[dict[str, Any]],
    required_history_end_date: str,
    *,
    review_only: bool = False,
) -> dict[str, Any]:
    """Explain the third-layer candidate gate without changing its decision."""
    completed = [x for x in history if str(x.get("date") or "") <= required_history_end_date]
    info_classes = list(row.get("_discovery_information_classes") or [])
    audit = {
        "code": str(row.get("code") or ""),
        "name": str(row.get("name") or ""),
        "sample_count": len(completed),
        "information_classes": info_classes,
        "review_only": review_only,
        "gate_status": "REJECTED",
        "rejection_reasons": [],
        "state_confirmation": [],
        "volume_amount_trend": {},
    }
    if len(completed) < MIN_HISTORY:
        if review_only:
            audit["gate_status"] = "HOLDING_REVIEW_ONLY"
            audit["rejection_reasons"] = ["holding_review_path"]
        elif len(completed) < SHORT_HISTORY_MIN:
            audit["rejection_reasons"] = ["short_history_below_minimum"]
        elif not set(info_classes) & {"NEW_RELATIVE_DIVERGENCE", "SHORT_HISTORY_CURRENT_CHANGE", "EXTERNAL_DRIVER_TRIGGER", "ACTIVE_STARTUP", "ACTIVE_RECOVERY", "ACTIVE_CONTINUATION", "ACTIVE_ROTATION_DIFFUSION"}:
            audit["rejection_reasons"] = ["short_history_without_current_change_signal"]
        else:
            audit["gate_status"] = "ACCEPTED_SHORT_HISTORY_EVALUATION_INPUT"
            audit["rejection_reasons"] = ["short_history_limited_not_full_trend_evidence"]
        return audit
    states = classify_states(completed)
    state_names = {str(item.get("state") or "") for item in states}
    audit["state_confirmation"] = sorted(state_names)
    trend_values = _volume_amount_trend(completed)
    audit["volume_amount_trend"] = trend_values
    research = _research_pullback_evidence(row, _num(row.get("_broad_return_median_pct")))
    if research and research.get("path") in info_classes:
        audit["research_path_evidence"] = research
    if row.get("_pit_completed_features"):
        audit["completed_session_features"] = row["_pit_completed_features"]
    trends = {
        (trend_values.get("volume") or {}).get("trend"),
        (trend_values.get("amount") or {}).get("trend"),
    }
    active_early = _active_early_evidence(row)
    if active_early:
        audit["active_early_evidence"] = active_early
    if "CONTRACTING" in trends and not active_early:
        audit["rejection_reasons"].append("volume_or_amount_contracting")
        if not _full_history_active_route(row, info_classes, state_names):
            audit["rejection_reasons"].append("no_trend_continuation_or_repair_route")
        return audit
    basis = _formal_admission_basis(row, completed, info_classes, states, volume_trend=trend_values)
    if not basis:
        audit["rejection_reasons"].append("no_trend_continuation_or_repair_route")
    elif basis["status"] == "ADMITTED":
        audit["gate_status"] = "ACCEPTED_FULL_HISTORY_CANDIDATE"
        audit["discovery_tier"] = basis["discovery_tier"]
    else:
        audit["gate_status"] = "ACCEPTED_EARLY_OBSERVATION_INPUT"
        audit["rejection_reasons"] = ["early_observation_limited_not_full_trend_evidence"]
    return audit



def _active_return_context(completed: list[dict[str, Any]], row: dict[str, Any]) -> dict[str, Any]:
    """Return PIT-bounded short-window position and chase evidence.

    This is explanatory evidence only. It does not reject a candidate or grant
    Trial/Confirm/capital authority.
    """
    history = [dict(item) for item in completed if _num(item.get("close")) is not None]
    current_close = _num(row.get("price"))
    if current_close is not None:
        history.append({
            "date": str(row.get("provider_timestamp") or "CURRENT_NODE"),
            "close": current_close,
            "high": _num(row.get("high")) or current_close,
            "low": _num(row.get("low")) or current_close,
            "amount": _num(row.get("amount")),
        })
    closes = [_num(item.get("close")) for item in history]
    closes = [float(value) for value in closes if value is not None and value > 0]
    if not closes:
        return {
            "status": "UNAVAILABLE",
            "reason": "NO_VALID_CLOSES",
            "chase_risk": "UNKNOWN",
        }
    result: dict[str, Any] = {
        "status": "CONFIRMED" if len(closes) >= 5 else "PARTIAL",
        "sample_count": len(closes),
        "return_5d_pct": None,
        "position_5d_range_pct": None,
        "distance_to_5d_high_pct": None,
        "distance_to_ma5_pct": None,
        "consecutive_up_days": 0,
        "amount_ratio_5d_vs_20d": None,
        "peer_return_5d_percentile": None,
        "chase_risk": "UNKNOWN",
        "chase_flags": [],
        "as_of": str(row.get("provider_timestamp") or "") or None,
    }
    if len(closes) >= 2:
        run = 0
        for current, previous in zip(reversed(closes), reversed(closes[:-1])):
            if current > previous:
                run += 1
            else:
                break
        result["consecutive_up_days"] = run
    if len(closes) < 5:
        result["reason"] = "INSUFFICIENT_5D_HISTORY"
        return result
    current = closes[-1]
    prior = closes[-6] if len(closes) >= 6 else closes[0]
    result["return_5d_pct"] = round((current / prior - 1) * 100, 4)
    lows = [_num(item.get("low")) for item in history[-5:]]
    highs = [_num(item.get("high")) for item in history[-5:]]
    lows = [float(value) for value in lows if value is not None and value > 0]
    highs = [float(value) for value in highs if value is not None and value > 0]
    if lows and highs:
        low_5 = min(lows)
        high_5 = max(highs)
        span = high_5 - low_5
        if span > 0:
            result["position_5d_range_pct"] = round((current - low_5) / span * 100, 4)
        result["distance_to_5d_high_pct"] = round((current / high_5 - 1) * 100, 4)
    ma5 = sum(closes[-5:]) / 5
    result["distance_to_ma5_pct"] = round((current / ma5 - 1) * 100, 4) if ma5 > 0 else None
    amounts = [_num(item.get("amount")) for item in completed]
    amounts = [float(value) for value in amounts if value is not None and value > 0]
    if len(amounts) >= 5:
        recent = sum(amounts[-5:]) / 5
        baseline_values = amounts[-20:] if len(amounts) >= 20 else amounts
        baseline = sum(baseline_values) / len(baseline_values)
        result["amount_ratio_5d_vs_20d"] = round(recent / baseline, 4) if baseline > 0 else None
    flags: list[str] = []
    if ((result["position_5d_range_pct"] or 0) >= 90
            and result["distance_to_5d_high_pct"] is not None and result["distance_to_5d_high_pct"] >= -1):
        flags.append("NEAR_5D_HIGH")
    if (result["distance_to_ma5_pct"] or 0) > 5:
        flags.append("EXTENDED_ABOVE_MA5")
    if (result["consecutive_up_days"] or 0) >= 3:
        flags.append("THREE_OR_MORE_UP_DAYS")
    if (result["return_5d_pct"] or 0) >= 8:
        flags.append("5D_RETURN_ELEVATED")
    result["chase_flags"] = flags
    result["amount_ratio_scope"] = "COMPLETED_HISTORY_ONLY_LAST_5_VS_LAST_20_INCLUSIVE_NOT_CURRENT_INTRADAY_AMOUNT"
    result.update(row.get("_peer_context") or {})
    proof = row.get("_pit_completed_features") or {}
    floor, ceiling = _num(proof.get("prior_5d_low")), _num(proof.get("prior_20d_high"))
    result["distance_to_prior_5d_low_pct"] = round((1 - floor/current)*100, 4) if floor and floor > 0 else None
    result["distance_to_prior_20d_high_pct"] = round((ceiling/current - 1)*100, 4) if ceiling and ceiling > 0 else None
    result["price_level_semantics"] = "OBSERVED_HISTORICAL_LEVELS_NOT_PRICE_TARGETS_OR_RISK_BUDGET"
    result["chase_risk"] = (
        "HIGH" if len(flags) >= 2 or "EXTENDED_ABOVE_MA5" in flags
        else "MEDIUM" if flags
        else "LOW"
    )
    return result


def _candidate(row: dict[str, Any], history: list[dict[str, Any]], required_history_end_date: str, management_review: dict[str, Any] | None = None, review_only: bool = False) -> dict[str, Any] | None:
    completed = [x for x in history if str(x.get("date") or "") <= required_history_end_date]
    info_classes = list(row.get("_discovery_information_classes") or [])
    if len(completed) < MIN_HISTORY:
        if not review_only and (len(completed) < SHORT_HISTORY_MIN or not set(info_classes) & {"NEW_RELATIVE_DIVERGENCE", "SHORT_HISTORY_CURRENT_CHANGE", "EXTERNAL_DRIVER_TRIGGER", "ACTIVE_STARTUP", "ACTIVE_RECOVERY", "ACTIVE_CONTINUATION", "ACTIVE_ROTATION_DIFFUSION"}):
            return None
        avg_amount = sum(float(x.get("amount") or 0) for x in completed[-20:]) / min(20, len(completed))
        return {
            "code": row["code"], "name": row["name"], "display_name": f'{row["name"]}（{row["code"]}）',
            "category": "OBSERVATION_EVALUATION_INPUT", "eligibility": "OBSERVATION_FULL_EVALUATION",
            "discovery_tier": "B", "opportunity_path": "SHORT_HISTORY_CURRENT_CHANGE",
            "management_identity": None, "auto_promote_to_observation": False,
            "trial_confirm_permission": False, "trade_signal": None, "decision_output_generated": False,
            "discovery_semantic": "NODE_LOCAL_OBSERVATION_EVALUATION_INPUT",
            "entered_states": [], "surfaced_states": [],
            "information_classes": info_classes,
            "external_driver_evidence": list(row.get("_external_driver_triggers") or []),
            "active_return_context": _active_return_context(completed, row),
        "discovery_spot": {k: row.get(k) for k in (
                "price", "change_pct", "amount", "amplitude_pct", "turnover_pct", "volume_ratio",
                "high", "low", "open", "prev_close", "return_60d_pct", "return_ytd_pct", "provider_timestamp"
            )},
            "historical_context": {
                "status": "SHORT_HISTORY_LIMITED", "as_of": completed[-1]["date"] if completed else None,
                "sample_count": len(completed), "listing_date": row.get("listing_date"),
                "avg_amount_20": round(avg_amount, 2),
                "volume_amount_trend": _volume_amount_trend(completed),
                "limitation": "不足65个已完成交易日；不得推导完整历史趋势状态。",
            },
            "comparison_basis": ["当前相对结构", "有限历史", "成交与可执行性", "风险收益", "资本效率"],
            "decision_boundary": "短历史仅授予本节点Observation资格完整评估；不得替代正式行情、Observation ADMIT或MASTER，不产生Trial/Confirm、金额或交易动作。",
            "management_review": management_review or {},
            "_holding_review_only": review_only,
        }
    current_states = classify_states(completed)
    admission_basis = _formal_admission_basis(row, completed, info_classes, current_states)
    if admission_basis is None and not review_only:
        return None
    if admission_basis is None and review_only:
        avg_amount = sum(float(x.get("amount") or 0) for x in completed[-20:]) / min(20, len(completed))
        return {
            "code": row["code"], "name": row["name"], "display_name": f'{row["name"]}（{row["code"]}）',
            "category": "HOLDING_EVIDENCE_REVIEW", "eligibility": "HOLDING_REVIEW_ONLY",
            "object_role": "HOLDING", "evaluation_status": "HOLDING_EVIDENCE_ONLY",
            "data_availability": "CONFIRMED", "sell_conclusion": "NO_SELL_CONCLUSION",
            "information_classes": info_classes, "entered_states": [], "surfaced_states": current_states,
            "active_return_context": _active_return_context(completed, row),
        "discovery_spot": {k: row.get(k) for k in (
                "price", "change_pct", "amount", "amplitude_pct", "turnover_pct", "volume_ratio",
                "high", "low", "open", "prev_close", "return_60d_pct", "return_ytd_pct", "provider_timestamp"
            )},
            "historical_context": {
                "status": "READY", "as_of": completed[-1]["date"] if completed else None,
                "sample_count": len(completed), "avg_amount_20": round(avg_amount, 2),
                "volume_amount_trend": _volume_amount_trend(completed),
            },
            "admission_basis": {"status": "NOT_ADMITTED", "reason": "未满足全市场Discovery正式准入条件；不影响持仓证据供MASTER复核。"},
            "comparison_basis": ["历史趋势/状态变化", "当前相对结构", "成交与可执行性", "风险收益", "资本效率"],
            "management_review": management_review or {},
            "holding_review_rule": "仅MASTER Formal Decision可结合持仓事实、固定止盈止损和资本竞争形成继续持有、减仓或退出判断。",
            "decision_boundary": "仅提供持仓复核证据，不生成买入、卖出、减仓、Trial、Confirm、金额或订单。",
            "_holding_review_only": True,
        }
    previous_states = _state_names(completed[:-1]) if len(completed) > MIN_HISTORY else set()
    entered = sorted({x["state"] for x in current_states} - previous_states)
    avg_amount = sum(float(x.get("amount") or 0) for x in completed[-20:]) / min(20, len(completed))
    early_observation = admission_basis.get("status") == "OBSERVATION_EARLY"
    actionable_early = early_observation and admission_basis.get("route") in ACTIVE_EARLY_PATHS
    return {
        "code": row["code"], "name": row["name"], "display_name": f'{row["name"]}（{row["code"]}）',
        "category": "OBSERVATION_EVALUATION_INPUT", "eligibility": "OBSERVATION_FULL_EVALUATION",
        "management_identity": None, "auto_promote_to_observation": False,
        # Discovery is an actionable recommendation input by default.  This is
        # not an order, Trial, Confirm or permission change; it tells the
        # consumer to start from BUY and record an explicit counter-evidence
        # reason before downgrading the candidate.
        "default_recommendation": None if early_observation else "BUY",
        "recommendation_status": "EARLY_TRIAL_EVALUATION_REQUIRED" if actionable_early else "OBSERVATION_ONLY" if early_observation else "BUY_UNLESS_DISPROVED",
        "recommendation_boundary": ("独立早期机会须由MASTER明确评估Trial资格；不是自动买入、观察身份或交易权限"
            if actionable_early else "仅供观察评估；不产生买卖建议、Trial/Confirm、金额或交易动作"
            if early_observation else "人工确认前的积极建议；不自动下单、不授予Trial/Confirm、不改变交易权限"),
        "trial_confirm_permission": False, "trade_signal": None, "decision_output_generated": False,
        "discovery_semantic": "NODE_LOCAL_OBSERVATION_EVALUATION_INPUT",
        "discovery_tier": admission_basis.get("discovery_tier", "B"),
        "opportunity_path": admission_basis.get("route"),
        "entered_states": entered, "surfaced_states": current_states, "information_classes": info_classes,
        "admission_basis": admission_basis,
        "external_driver_evidence": list(row.get("_external_driver_triggers") or []),
        "active_return_context": _active_return_context(completed, row),
        "discovery_spot": {k: row.get(k) for k in (
            "price", "change_pct", "amount", "amplitude_pct", "turnover_pct", "volume_ratio",
            "high", "low", "open", "prev_close", "return_60d_pct", "return_ytd_pct", "provider_timestamp"
        )},
        "historical_context": {
            "status": "READY", "as_of": completed[-1]["date"], "sample_count": len(completed),
            "avg_amount_20": round(avg_amount, 2),
            "volume_amount_trend": _volume_amount_trend(completed),
        },
        "comparison_basis": ["历史趋势/状态变化", "当前相对结构", "成交与可执行性", "风险收益", "资本效率"],
        "decision_boundary": ("独立早期机会必须进入MASTER完整机会及Trial资格判断，明确支持、反证、失效条件和合法金额；不得因EARLY身份默认0元。Discovery不授予权限。"
            if actionable_early else "仅提供早期观察证据，不判断Trial/Confirm、金额或交易动作。"
            if early_observation else "默认按买入建议起点进入正式判断；只有明确反证才降级或否决。该建议不自动产生Trial/Confirm、金额或交易动作。"),
        "management_review": management_review or {},
    }



def attach_formal_quotes(discovery: dict[str, Any], market_quote: dict[str, Any]) -> dict[str, Any]:
    """Attach routed price evidence to the *actual* candidate schema.

    Bound production quotes must carry a verified same-node identity, or be
    independently request-local router quotes with actual legal timestamps.
    Historical flat fixtures without a batch remain readable but missing
    freshness never becomes executable permission.
    """
    identity=str(discovery.get("source_snapshot_identity") or "")
    day=str(discovery.get("market_date") or "")
    binding=market_quote.get("candidate_quote_binding") or {}
    cutoff=_quote_datetime(market_quote.get("generated_at_beijing") or binding.get("quote_publication_cutoff_beijing"))
    freshness_limit=900
    def code_of(value):
        return str(value or "").upper().replace(".SH","").replace(".SZ","")
    def check(quote):
        if not isinstance(quote,dict):return None
        quality=str(quote.get("quality_status") or "").upper();freshness=str(quote.get("freshness") or "").upper()
        if quality not in {"PASS","DEGRADED"} or (_num(quote.get("latest_price")) or 0)<=0 or quote.get("direct_quote") is False:
            return None
        supplied=quote.get("evidence_fitness") or {}
        if supplied and not (supplied.get("object_fact") and supplied.get("observation_evaluation")):
            return None
        stamp=_quote_datetime(quote.get("data_time_beijing"))
        if identity:
            if not stamp or not cutoff or stamp>cutoff or stamp.date().isoformat()!=day:
                return None
            bound=quote.get("bound_snapshot_identity")
            if bound and bound!=identity:
                return None
            if not bound and not str(quote.get("refresh_source") or "").startswith("QUERY_TIME_PROVIDER"):
                return None  # generic cached rows have no independent formal-route binding
            if binding and (binding.get("status")!="VERIFIED" or binding.get("source_snapshot_identity")!=identity):
                return None
            if binding and not bound:
                return None
            if freshness=="FRESH":
                if quality!="PASS" or (cutoff-stamp).total_seconds()>freshness_limit:
                    return None
                def continuous(t):
                    return clock_time(9,30)<=t.time()<clock_time(11,30) or clock_time(13,0)<=t.time()<clock_time(14,57)
                if not continuous(stamp) or not continuous(cutoff):return None
            elif freshness=="SESSION_REFERENCE":
                # Bound scheduled references are certified in the existing
                # router; request-local ones must explicitly furnish fitness.
                if not supplied or supplied.get("executable_price") is not False:
                    return None
            else:return None
        elif freshness not in {"","FRESH","SESSION_REFERENCE"}:
            return None
        executable=bool(freshness=="FRESH" and quality=="PASS" and (not supplied or supplied.get("executable_price") is True))
        status="SESSION_REFERENCE_READY" if freshness=="SESSION_REFERENCE" else "READY"
        fitness={"object_fact":True,"observation_evaluation":True,
                 "capital_candidate_evaluation":bool(not supplied or supplied.get("capital_candidate_evaluation")),
                 "executable_price":executable,"trade_amount_or_shares":bool(executable and (not supplied or supplied.get("trade_amount_or_shares")))}
        return status,fitness,stamp
    quotes={}
    for quote in market_quote.get("quotes") or []:
        if isinstance(quote,dict):
            symbol=code_of(quote.get("symbol") or quote.get("code"))
            if symbol:quotes.setdefault(symbol,[]).append(quote)
    nested=discovery.get("discovery")
    source=nested if isinstance(nested,dict) and isinstance(nested.get("candidates"),list) else discovery
    failures={code_of(x.get("symbol") or x.get("code")):str(x.get("error") or "NO_VERIFIED_FORMAL_QUOTE")
              for x in market_quote.get("refresh_failures") or [] if isinstance(x,dict)}
    candidates=[]
    for item in source.get("candidates") or []:
        if not isinstance(item,dict):continue
        code=code_of(item.get("code"))
        choices=list(quotes.get(code,[]))
        # Preserve an independently bound canonical quote when request-local
        # refresh failed or merely produced a worse/older reference.
        prior=item.get("formal_quote")
        if identity and isinstance(prior,dict) and prior.get("bound_snapshot_identity")==identity:
            choices.append(prior)
        accepted=[(q,check(q)) for q in choices]
        accepted=[(q,c) for q,c in accepted if c]
        invalidated=None
        reason=None
        if accepted:
            q,(status,fitness,_)=max(accepted,key=lambda v:(v[1][1]["executable_price"],v[1][2].timestamp() if v[1][2] else 0))
            if identity and not q.get("bound_snapshot_identity"):
                q={**q,"bound_snapshot_identity":identity,"bound_snapshot_path":discovery.get("latest_snapshot"),
                   "quote_source_binding":"REQUEST_LOCAL_ROUTER","quote_observed_at_beijing":cutoff.isoformat(),
                   "evidence_fitness":fitness}
            # No formal amount/action is formed here.
        else:
            q={};status="UNAVAILABLE";fitness={k:False for k in ("object_fact","observation_evaluation","capital_candidate_evaluation","executable_price","trade_amount_or_shares")}
            reason=failures.get(code) or item.get("formal_quote_status_reason") or "NO_VERIFIED_FORMAL_QUOTE"
            invalidated=item.get("formal_quote_invalidated_evidence")
            if identity and isinstance(prior,dict) and prior.get("bound_snapshot_identity")==identity and prior.get("freshness")=="FRESH":
                stamp=_quote_datetime(prior.get("data_time_beijing"))
                if stamp and cutoff and (cutoff-stamp).total_seconds()>freshness_limit:
                    invalidated=prior
                    reason="EXECUTABLE_QUOTE_EXPIRED_BEFORE_CONSUMER"
                elif stamp and cutoff and not (clock_time(9,30)<=cutoff.time()<clock_time(11,30) or clock_time(13,0)<=cutoff.time()<clock_time(14,57)):
                    invalidated=prior
                    reason="EXECUTABLE_QUOTE_OUTSIDE_CONTINUOUS_SESSION"
        candidates.append({**item,"formal_quote":q,"formal_quote_status":status,
                           "formal_quote_status_reason":reason,"formal_quote_invalidated_evidence":invalidated,
                           "formal_quote_revalidation_cutoff_beijing":cutoff.isoformat() if cutoff else None,
                           "formal_quote_evidence_fitness":fitness,
                           "formal_quote_rule":"独立对象级正式路由行情；已结束交易参考不得冒充可执行价格、金额或份额依据。"})
    coverage=sum(x["formal_quote_status"] in {"READY","SESSION_REFERENCE_READY"} for x in candidates)
    if source is nested:
        result={**discovery,"discovery":{**source,"candidates":candidates,"formal_quote_coverage":coverage},"formal_quote_coverage":coverage}
        if isinstance(discovery.get("candidates"),list):result["candidates"]=candidates
        return result
    return {**discovery,"candidates":candidates,"formal_quote_coverage":coverage}


def _repair_provider_history(row, seed, dates, history_end):
    # First try only the missing same-provider dates with an immutable overlap.
    if (seed and dates and seed[-1].get("_provider") == "hithink_finance_history"
            and seed[-1].get("date") < history_end):
        try:
            extra = fetch_hithink_daily_history_bounded(str(row["code"]), int(row.get("market_id") or 0),
                history_end, 90, start_date=seed[-1]["date"])
            merged = maintenance.merge_incremental(seed, extra, dates, row.get("prev_close"))
            if len(merged) >= MIN_HISTORY:
                return merged, "HITHINK_INCREMENTAL_BOUNDED_REPAIR"
        except Exception:
            pass  # existing bounded fallback chain, only for this affected code
    history = fetch_daily_history(str(row["code"]), int(row.get("market_id") or 0), history_end, 90)
    return history, f"{str((history[0] if history else {}).get('_provider') or 'provider').upper()}_BOUNDED_REPAIR"


def _warm_price_history_backlog(root, market_date, node, rows, seeds, packets, dates, history_end,
                                 node_history, pulse_slot=None, already_attempted=None):
    """Independent acquisition budget; only missing usable features are eligible.

    Short provider histories with a confirmed latest date are recorded, rather
    than perpetually requesting unavailable pre-listing dates. A failed object
    has a one-pulse cooldown and is retried on a later valid node.
    """
    started=time.monotonic()
    cap = HISTORY_WARMUP_CLOSE_ATTEMPTS if node=="close" else HISTORY_WARMUP_PULSE_ATTEMPTS
    seconds=HISTORY_WARMUP_CLOSE_SECONDS if node=="close" else HISTORY_WARMUP_PULSE_SECONDS
    previous=maintenance.archive(root,market_date).get("maintenance_attempts") or {}
    attempts={}
    ready, short, missing, deferred, base_deferred = 0,0,[],0,0
    already_attempted=set(already_attempted or ())
    for row in rows:
        code=str(row.get("code") or "")
        if not code or (row.get("_discovery_quote_time") or {}).get("status")!="DIRECTIONAL_ELIGIBLE":
            continue
        # Candidate validation may have acquired this object during the base
        # window. Reuse that fact before allocating any extra requests.
        seed=node_history.get(code) or seeds.get(code) or []
        existing_proof=row.get("_pit_completed_features") or {}
        if (code not in already_attempted and existing_proof.get("sample_count",0)>=MIN_HISTORY
                and existing_proof.get("status") in {"CONFIRMED","CONFIRMED_PRICE_ONLY"}):
            ready+=1;continue
        proof=(_fresh_pit_feature_history(row,(seed,),dates).get("_pit_completed_features") or {}) if seed else {}
        if proof.get("status")=="CONFIRMED" and proof.get("sample_count",0)>=MIN_HISTORY:
            ready+=1;continue
        chain,bridge=maintenance.price_bridge(seed,packets,code,dates,row.get("prev_close"))
        if len(chain)>=MIN_HISTORY:
            ready+=1;continue
        if (proof.get("status")=="CONFIRMED" and seed and seed[-1].get("date")==history_end):
            short+=1;continue
        if code in already_attempted:
            base_deferred+=1;continue
        last=previous.get(code) or {}
        if last.get("target_date")==history_end and last.get("status") in {"SHORT_HISTORY","CONFIRMED"}:
            # Re-evaluate actual seed first; if it is unavailable after a
            # concurrent publish, allow a repair rather than trusting a receipt.
            if seed and seed[-1].get("date")==history_end and maintenance.equal_price(seed[-1].get("close"),row.get("prev_close")):
                short+=1;continue
        if last.get("target_date")==history_end and last.get("status")=="FAILED":
            ts=_quote_datetime(last.get("attempted_at_beijing"))
            if ts and (datetime.now(BEIJING)-ts).total_seconds()<600:
                deferred+=1;continue
        missing.append((row,seed))
    # Recent missing spans and new objects alternate; no exposure, direction
    # or return score. Hash rotates within equivalent backlog groups.
    def key(pair):
        row,seed=pair
        end=seed[-1].get("date") if seed else None
        gap=(len(dates)-1-dates.index(end)) if end in dates else 999
        return (gap,hashlib.sha256(f"{market_date}|{pulse_slot}|HISTORY_WARMUP|{row['code']}".encode()).hexdigest())
    old=sorted([x for x in missing if x[1]],key=key)
    new=sorted([x for x in missing if not x[1]],key=key)
    ordered=[]
    for i in range(max(len(old),len(new))):
        if i<len(old):ordered.append(old[i])
        if i<len(new):ordered.append(new[i])
    def obtain(row,seed):
        h,source=_repair_provider_history(row,seed,dates,history_end)
        proof=_fresh_pit_feature_history(row,(h,),dates).get("_pit_completed_features") or {}
        if proof.get("status")!="CONFIRMED" or proof.get("end_date")!=history_end:
            raise ValueError("provider history does not match current legal prior close or contiguous dates")
        return h,source,proof
    index=0;confirmed=0;short_new=0
    while index<min(len(ordered),cap) and time.monotonic()-started<seconds:
        batch=ordered[index:min(index+MAX_HISTORY_FETCH_WORKERS,cap)]
        index+=len(batch)
        with ThreadPoolExecutor(max_workers=MAX_HISTORY_FETCH_WORKERS,thread_name_prefix="etf-history-warmup") as pool:
            futures=[pool.submit(obtain,row,seed) for row,seed in batch]
            for (row,seed),f in zip(batch,futures):
                code=str(row["code"])
                receipt={"target_date":history_end,"attempted_at_beijing":datetime.now(BEIJING).isoformat(timespec="microseconds")}
                try:
                    h,source,proof=f.result()
                    node_history[code]=h
                    if proof["sample_count"]>=MIN_HISTORY:
                        confirmed+=1;status="CONFIRMED"
                    else:
                        short_new+=1;status="SHORT_HISTORY"
                    receipt.update(status=status,source=source,sample_count=proof["sample_count"],
                        reference_prev_close=row.get("prev_close"),history_digest=maintenance.digest(h))
                except Exception as exc:
                    receipt.update(status="FAILED",error=str(exc)[-240:])
                attempts[code]=receipt
    return attempts,{"status":"BACKLOG_REPAIR_CHECKED","eligible_ready_price_windows":ready,"eligible_short_history":short,
                     "missing_before":len(missing)+deferred+base_deferred,"cooldown_deferred":deferred,"previously_attempted_this_node":base_deferred,"attempted":len(attempts),
                     "confirmed":confirmed,"short_history":short_new,
                     "failed":sum(x.get("status")=="FAILED" for x in attempts.values()),
                     "remaining_without_full_price_window":max(0,len(missing)+deferred+base_deferred-confirmed),
                     "attempt_cap":cap,"soft_elapsed_budget_seconds":seconds,
                     "elapsed_seconds":round(time.monotonic()-started,3),
                     "semantics":"CACHE_ONLY_NO_CANDIDATE_SEAT_OR_TRADE_AUTHORITY"}


def _candidate_order_key(item):
    # Final admission strength precedes the validation budget that collected
    # it. An extension EARLY cannot be displaced by a base WATCH_ONLY;
    # the base window has priority only for otherwise equivalent tiers.
    tier = {"QUALIFIED": 0, "EARLY": 1, "WATCH_ONLY": 2}
    return (tier.get(str(item.get("candidate_selection_tier") or "WATCH_ONLY"), 9),
            bool(item.get("active_early_extension")),
            int(item.get("queue_position") or 10**9), str(item.get("code") or ""))


def discover_formal_candidates(
    root: Path,
    *,
    market_date: str,
    required_history_end_date: str | None = None,
    managed_codes: set[str],
    held_codes: set[str] | None = None,
    spot_rows: list[dict[str, Any]] | None = None,
    history_by_code: dict[str, list[dict[str, Any]]] | None = None,
    external_driver_context: dict[str, Any] | None = None,
    verified_spot_rows: list[dict[str, Any]] | None = None,
    quote_snapshot: dict[str, Any] | None = None,
    previous_research_artifact: dict[str, Any] | None = None,
    probe_held_only: bool = False,
    pulse_rotation_slot: int | None = None,
    maintain_history: bool = False,
) -> dict[str, Any]:
    generated_dt = datetime.now(BEIJING)
    generated = generated_dt.isoformat(timespec="seconds")
    if required_history_end_date is None:
        required_history_end_date = required_completed_history_date(root, generated_dt.date().isoformat())
    broad_started = time.monotonic()
    held_codes = {str(x) for x in (held_codes or set())}
    prior_catalog = _prior_identity_catalog(root, market_date, required_history_end_date) if spot_rows is None else None
    try:
        if spot_rows is not None:
            broad = list(spot_rows)
            broad_source_meta = {"injected_spot_rows": len(broad)}
        else:
            broad, broad_source_meta = (fetch_reconciled_broad_etf_spot(market_date, prior_catalog)
                                        if prior_catalog else fetch_reconciled_broad_etf_spot(market_date))
    except Exception as exc:
        return {
            "status": "DEGRADED", "generated_at_beijing": generated,
            "source": "HITHINK_IDENTITY_TENCENT_QUOTES_UNAVAILABLE",
            "coverage_status": "UNAVAILABLE", "empty_reason": "BROAD_IDENTITY_OR_QUOTE_ACQUISITION_FAILED",
            "broad_universe_count": 0, "candidates": [], "error": str(exc)[-500:],
            **({"research_trace": {"coverage_status": "UNAVAILABLE", "objects": [],
                "semantics": "BROAD_ACQUISITION_FAILED_NOT_A_ZERO_DISCOVERY"}} if quote_snapshot is not None and not probe_held_only else {}),
            "identity_catalog": prior_catalog,
            "holding_reviews": [{"code": code, "object_role": "HOLDING",
                "evaluation_status": "DISCOVERY_EVIDENCE_UNAVAILABLE", "data_availability": "NOT_CONFIRMED",
                "sell_conclusion": "NO_SELL_CONCLUSION"} for code in sorted(held_codes)],
            "broad_acquisition_elapsed_seconds": round(time.monotonic() - broad_started, 3),
            "decision_boundary": "广域发现失败不删除持仓/观察ETF，也不阻塞其现有正式MASTER链。",
        }
    broad_elapsed = round(time.monotonic() - broad_started, 3)
    # Keep the broad universe from the discovery provider, but overwrite any
    # overlapping objects with the verified A-share pulse facts.  The verified
    # snapshot is the node-local source of truth for price/change/amount; using
    # a fresh after-hours provider response here can otherwise make the same
    # close node reclassify intraday objects as if they disappeared.
    if verified_spot_rows:
        close_source_confirmation = _corroborate_broad_close_source(broad, verified_spot_rows, quote_snapshot or {})
        broad_source_meta["close_source_corroboration"] = close_source_confirmation
        if close_source_confirmation.get("confirmed"):
            broad = [{**row, "_broad_close_source_corroboration": {"confirmed": True}} for row in broad]
        verified_by_code = {
            str(row.get("code") or row.get("symbol") or ""): row
            for row in verified_spot_rows
            if str(row.get("code") or row.get("symbol") or "")
        }
        merged = []
        for row in broad:
            code = str(row.get("code") or "")
            verified = verified_by_code.get(code)
            if not verified:
                merged.append(row)
                continue
            merged_row = dict(row)
            for source_key, target_key in (("close", "price"), ("change_pct", "change_pct"), ("amount", "amount"), ("volume", "volume"), ("high", "high"), ("low", "low"), ("open", "open"), ("prev_close", "prev_close")):
                if _num(verified.get(source_key)) is not None:
                    merged_row[target_key] = _num(verified.get(source_key))
            if verified.get("provider_name"):
                merged_row["name"] = str(verified["provider_name"])
            # The overlaid market price and its provenance are one fact,
            # even if its numeric value happens to match the broad quote.
            merged_row["_verified_spot_row"] = verified
            merged_row["provider_timestamp"] = verified.get("provider_timestamp_ms") or verified.get("as_of_beijing")
            merged_row["_pullback_quote_timestamp"] = merged_row["provider_timestamp"]
            merged_row["verified_spot_source"] = "A_SHARE_VERIFIED_SNAPSHOT"
            merged.append(merged_row)
        broad = merged
        broad_source_meta["verified_spot_overlay_count"] = sum(1 for row in broad if row.get("verified_spot_source"))
    # Hyperliquid is a parallel continuous-market fact domain. It can widen
    # the evidence-acquisition queue for economically mapped ETFs, but it does
    # not create or promote Discovery candidates or grant trade authority.
    broad = _apply_external_driver_triggers(broad, external_driver_context)
    hyperliquid_contribution = build_contribution(context=external_driver_context or {}, task="DISCOVERY")
    prefilter_started = time.monotonic()
    held_codes = {str(x) for x in (held_codes or set())}
    try:
        monitor_config = json.loads((root / "config/market/market_monitor_config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        monitor_config = {}
    products = (monitor_config.get("discovery_product_evidence") or {}).get("products") or {}
    broad = [_apply_discovery_product_evidence(row, products, market_date) for row in broad]
    if quote_snapshot is not None or spot_rows is None:
        quote_context = quote_snapshot or {}
        observed = datetime.now(BEIJING)
        if spot_rows is not None and quote_context:
            observed = _quote_datetime(quote_context.get("captured_at_beijing")) or observed
        try:
            freshness_limit = int(json.loads((root / "config/runtime_policy.json").read_text()).get("fresh_max_age_seconds", 900))
        except (FileNotFoundError, ValueError, TypeError):
            freshness_limit = 900
        retained_close = _same_day_close_reference(root, market_date, quote_context)
        if retained_close:
            broad = [{**row, "_retained_same_day_close_reference": retained_close.get(str(row.get("code") or ""))}
                     for row in broad]
        broad = [{**row, "_discovery_quote_time": _discovery_quote_time_evidence(
            row, market_date, quote_context, observed, freshness_limit
        )} for row in broad]
        if not probe_held_only and previous_research_artifact:
            broad, retained_count = _retain_midday_research_references(
                root, broad, previous_research_artifact, quote_context, market_date, observed, freshness_limit
            )
            broad_source_meta["retained_midday_research_reference_count"] = retained_count
    directional = [row for row in broad if (row.get("_discovery_quote_time") or {}).get("status") != "REFERENCE_ONLY"]
    broad_source_meta["directional_quote_eligible_count"] = len(directional)
    broad_source_meta["directional_quote_reference_only_count"] = len(broad) - len(directional)
    unverified_directional_count = sum(
        (row.get("_discovery_quote_time") or {}).get("status") == "REFERENCE_ONLY"
        and (row.get("_discovery_quote_time") or {}).get("reason") not in {"NON_TRADABLE_QUOTE", "SUSPENDED_OR_HALTED"}
        for row in broad
    )
    broad_source_meta["unverified_directional_quote_count"] = unverified_directional_count
    broad_median = _broad_return_median(directional)
    active_research = quote_snapshot is not None and not probe_held_only
    rolling_history = (dict(maintenance.archive(root, market_date).get("histories") or {}) if active_research
                       and history_by_code is None else load_discovery_history_snapshot(root, market_date)
                       if history_by_code is None else {})
    feature_dates = _pullback_history_dates(root, market_date, required_history_end_date)
    maintenance_enabled = bool(maintain_history and history_by_code is None and not probe_held_only and quote_snapshot and feature_dates)
    seeds, packets, full_seeds = maintenance.load_rolling_inputs(root, market_date, feature_dates) if maintenance_enabled else ({},{},{})
    if maintenance_enabled:
        lightweight_history = {}
        for packet in packets.values():
            for code,bar in packet["bars"].items():
                lightweight_history.setdefault(code,[]).append(bar)
        dated_history = seeds
    else:
        lightweight_history, dated_history = _load_broad_close_history(root, feature_dates) if history_by_code is None and feature_dates else ({}, {})
    feature_inputs = rolling_history if history_by_code is None else (history_by_code if quote_snapshot else {})
    enriched_broad=[]
    for raw in broad:
        code=str(raw.get("code") or "")
        row=_pit_feature_history(raw,(feature_inputs.get(code),seeds.get(code),lightweight_history.get(code)),feature_dates)
        if maintenance_enabled and (row.get("_pit_completed_features") or {}).get("sample_count",0)<MIN_HISTORY:
            for seed in (seeds.get(code),full_seeds.get(code)):
                bridged=_apply_price_bridge(raw,seed,packets,feature_dates)
                if (bridged.get("_pit_completed_features") or {}).get("sample_count",0)>(row.get("_pit_completed_features") or {}).get("sample_count",0):
                    row=bridged
        enriched_broad.append(_dated_repair_lead(row,dated_history.get(code),feature_dates))
    broad=enriched_broad
    learning = maintenance.load_mature_research_learning(root, market_date) if active_research else {}
    active_pre = (build_active_return_discovery(
        _research_inputs(broad), market_date=market_date,
        path_feedback=learning.get("paths"), historical_samples=learning.get("samples"),
        pulse_slot=pulse_rotation_slot, max_highlights=ACTIVE_RETURN_RESEARCH_HIGHLIGHTS,
    ) if active_research else None)
    peer_cohort = _build_peer_cohort(broad)
    broad_source_meta["dated_repair_lead_count"] = sum(bool(row.get("_dated_repair_lead")) for row in broad)
    broad_source_meta["pit_feature_coverage_count"] = sum(bool(row.get("_pit_completed_features")) for row in broad)
    broad_source_meta["broad_close_feature_history_code_count"] = len(lightweight_history)
    broad_source_meta["price_bridge_feature_count"] = sum((r.get("_pit_completed_features") or {}).get("status")=="CONFIRMED_PRICE_ONLY" for r in broad)
    broad_source_meta["complete_price_window_count"] = sum((r.get("_pit_completed_features") or {}).get("sample_count",0)>=MIN_HISTORY for r in broad)
    broad_source_meta["rolling_provider_seed_count"] = len(seeds)
    broad_source_meta["verified_completed_close_packet_count"] = len(packets)
    unvalidated_codes = {
        str(row.get("code") or "")
        for row in broad
        if str(row.get("code") or "")
        and not _history_is_current_for_required_date(
            rolling_history.get(str(row.get("code") or "")), required_history_end_date,
        )
    }
    directional = [row for row in broad if (row.get("_discovery_quote_time") or {}).get("status") != "REFERENCE_ONLY"]
    prefiltered = [] if active_research else _bounded_prefilter(
        [row for row in directional if str(row.get("code") or "") not in held_codes],
        held_codes, market_date, pulse_slot=pulse_rotation_slot,
        unvalidated_codes=unvalidated_codes,
    )
    pullback_dates = []
    pullback_history = rolling_history if history_by_code is None else history_by_code
    if not active_research and not probe_held_only and pullback_history:
        pullback_dates = _pullback_history_dates(root, market_date, required_history_end_date)
        prefiltered = _compete_for_continuation_seats(
            prefiltered, pullback_history, held_codes, market_date, pulse_rotation_slot, pullback_dates,
        )
    if active_research:
        # All usable cached data were already scanned above. The bounded
        # queue is ONLY for obtaining missing same-provider evidence.
        research_rows = _research_inputs(broad)
        lead_order = {str(x.get("code")): i for i, x in enumerate((active_pre or {}).get("priority_order") or [])}
        previous_attempts = (maintenance.archive(root, market_date).get("maintenance_attempts") or {}) if maintenance_enabled else {}
        missing = []
        for row in research_rows:
            code = str(row["code"])
            if code in held_codes or not row["_research_economic_eligible"]:
                continue
            if (row.get("_discovery_quote_time") or {}).get("status") != "DIRECTIONAL_ELIGIBLE":
                continue
            proof = row.get("_pit_completed_features") or {}
            if proof.get("status") == "CONFIRMED":
                continue  # valid full or real short same-provider history is free local evidence
            receipt = previous_attempts.get(code) or {}
            if receipt.get("target_date") == required_history_end_date and receipt.get("status") == "FAILED":
                ts = _quote_datetime(receipt.get("attempted_at_beijing"))
                if ts and (datetime.now(BEIJING)-ts).total_seconds() < 600:
                    continue
            row = dict(row)
            row["_discovery_information_classes"] = []
            row["_validation_competition_lane"] = "ACTIVE_RESEARCH_MISSING_PROVIDER"
            missing.append(row)
        # Current research highlights with incomplete provider proof first;
        # the remaining cold objects rotate independently, not by daily rise.
        missing.sort(key=lambda r: (lead_order.get(r["code"], 10**9),
            hashlib.sha256(f"{market_date}|{pulse_rotation_slot}|MISSING_PROVIDER|{r['code']}".encode()).hexdigest()))
        prefiltered = []
        seen_exposure = set()
        deferred = []
        for row in missing:
            key = row["exposure_key"]
            if key not in seen_exposure:
                prefiltered.append(row)
                seen_exposure.add(key)
            else:
                deferred.append(row)
        prefiltered.extend(deferred)
        if history_by_code is not None:
            # Injected point-in-time replays never fetch later provider facts.
            prefiltered = []
        for i, row in enumerate(prefiltered, 1):
            row["_queue_position"] = i
    broad_by_code_for_holdings = {str(item.get("code") or ""): item for item in broad if str(item.get("code") or "")}
    held_rows = [broad_by_code_for_holdings[code] for code in sorted(held_codes) if code in broad_by_code_for_holdings]
    held_row_codes = {str(item.get("code") or "") for item in held_rows}
    prefiltered = held_rows + [item for item in prefiltered if str(item.get("code") or "") not in held_row_codes]
    if probe_held_only:
        # Read-only validation mode: force every held ETF available in the
        # broad universe into the existing history-validation path. This does
        # not alter the production candidate queue or persist any state.
        broad_by_code_for_probe = {
            str(item.get("code") or ""): item
            for item in broad
            if str(item.get("code") or "")
        }
        held_probe_rows = [
            broad_by_code_for_probe[code]
            for code in sorted(held_codes)
            if code in broad_by_code_for_probe
        ]
        prefiltered = []
        for item in held_probe_rows:
            tagged = dict(item)
            tagged["_discovery_information_classes"] = _information_classes(item, broad_median)
            tagged["_broad_return_median_pct"] = broad_median
            prefiltered.append(tagged)
    prefilter_elapsed = round(time.monotonic() - prefilter_started, 3)
    holding_history_success_budget = len(prefiltered) if probe_held_only else len(held_rows)
    opportunity_history_success_budget = (0 if probe_held_only else ACTIVE_RETURN_NETWORK_ATTEMPTS
                                          if active_research else MAX_OPPORTUNITY_HISTORY_SUCCESS_BUDGET)
    history_success_budget = (
        len(prefiltered)
        if probe_held_only
        else min(
            len(prefiltered),
            holding_history_success_budget + opportunity_history_success_budget,
        )
    )
    max_history_attempts = min(len(prefiltered), history_success_budget * MAX_HISTORY_ATTEMPT_MULTIPLIER)
    if active_research:
        max_history_attempts = min(len(prefiltered), holding_history_success_budget + ACTIVE_RETURN_NETWORK_ATTEMPTS)
    # If the bounded first validation window produces no opportunity
    # candidate, production Discovery may inspect a limited number of
    # subsequent queue objects.  This preserves the bounded resource contract
    # while preventing an all-rejected first window from becoming a false
    # market-wide zero. Injected test/replay runs keep the original budget.
    effective_history_success_budget = history_success_budget
    effective_opportunity_success_budget = opportunity_history_success_budget
    fallback_validation_rounds = 0
    active_early_extension_checked = active_research
    active_early_extension_end = None
    active_early_extension_codes = []
    active_early_extension_succeeded = 0
    candidates = []
    holding_evidence_by_code: dict[str, dict[str, Any]] = {}
    failures = []
    node_history = dict((maintenance.archive(root,market_date).get("histories") or {}) if maintenance_enabled else rolling_history)
    provider_repair_receipts={}
    snapshot_dirty = False
    history_attempted = 0
    history_succeeded = 0
    opportunity_history_succeeded = 0
    history_reused = 0
    history_repair_attempted = 0
    history_validation_audit: list[dict[str, Any]] = []
    repaired_research_rows = {}
    started = time.monotonic()
    def resolve_history(row: dict[str, Any]) -> tuple[list[dict[str, Any]], str, bool, bool]:
        code = str(row["code"])
        history = (history_by_code or {}).get(code) if history_by_code is not None else node_history.get(code)
        if history_by_code is None and history is not None and not _history_is_current_for_required_date(history, required_history_end_date):
            history = None
        history_source = "INJECTED" if history_by_code is not None and history is not None else ("DISCOVERY_NODE_HISTORY" if history is not None else None)
        reused = history_source == "DISCOVERY_NODE_HISTORY"
        repair_attempted = False
        if history is None and maintenance_enabled:
            prior=seeds.get(code)
            proof=(_fresh_pit_feature_history(row,(prior,),feature_dates).get("_pit_completed_features") or {}) if prior else {}
            if prior and proof.get("status")=="CONFIRMED" and proof.get("end_date")==required_history_end_date:
                history,history_source,reused=prior,"VALIDATED_CROSS_DAY_PROVIDER_HISTORY",True
        if history is None:
            history = load_validated_history(root, code, required_history_end_date, 90)
            if history is not None and not _history_is_current_for_required_date(history, required_history_end_date):
                history = None
            history_source = "VALIDATED_EXISTING_HISTORY" if history is not None else None
            reused = history is not None
        if history is None:
            repair_attempted = True
            if maintenance_enabled:
                history,history_source=_repair_provider_history(row,seeds.get(code),feature_dates,required_history_end_date)
            else:
                history = fetch_daily_history(code, int(row.get("market_id") or 0), required_history_end_date, 90)
                provider = str((history[0] if history else {}).get("_provider") or "bounded_provider_repair").upper()
                history_source = f"{provider}_BOUNDED_REPAIR"
        if maintenance_enabled and (row.get("_discovery_quote_time") or {}).get("status")=="DIRECTIONAL_ELIGIBLE":
            validated=_fresh_pit_feature_history(row,(history,),feature_dates).get("_pit_completed_features") or {}
            if validated.get("status")!="CONFIRMED":
                if not repair_attempted:
                    repair_attempted=True;reused=False
                    history,history_source=_repair_provider_history(row,seeds.get(code),feature_dates,required_history_end_date)
                    validated=_fresh_pit_feature_history(row,(history,),feature_dates).get("_pit_completed_features") or {}
                if validated.get("status")!="CONFIRMED":
                    raise ValueError("completed provider history not bound to valid current prior close")
            if validated.get("sample_count",0)<MIN_HISTORY:
                history=maintenance.provider_suffix(history,feature_dates)
        return history, str(history_source or ""), reused, repair_attempted

    # Preserve deterministic queue semantics and the successful-evidence budget.
    # Only independent provider repairs inside the current queue window overlap.
    # A batch is never wider than the remaining success seats, so concurrency
    # cannot over-consume the bounded success resource contract.
    queue_index = 0
    while queue_index < len(prefiltered):
        # All available held rows are deliberately attempted first. Failure
        # or missing held data must not donate an extra opportunity seat.
        if queue_index < holding_history_success_budget:
            batch_size = min(MAX_HISTORY_FETCH_WORKERS, holding_history_success_budget - queue_index)
        else:
            extension_exhausted = active_early_extension_end is not None and queue_index >= active_early_extension_end
            if opportunity_history_succeeded >= effective_opportunity_success_budget or extension_exhausted:
                extended = False
                if not active_early_extension_checked and opportunity_history_success_budget > 0:
                    active_early_extension_checked = True
                    prefiltered, extension = _select_active_early_extension(prefiltered, queue_index, holding_history_success_budget)
                    if extension:
                        active_early_extension_codes = [row["code"] for row in extension]
                        active_early_extension_end = queue_index + len(extension)
                        effective_opportunity_success_budget += len(extension)
                        extended = True
                if not extended:
                    if (not active_research and not candidates and history_by_code is None and fallback_validation_rounds < 2
                            and opportunity_history_success_budget > 0
                            and effective_opportunity_success_budget < opportunity_history_success_budget * 3):
                        fallback_validation_rounds += 1
                        active_early_extension_end = None
                        effective_opportunity_success_budget = min(
                            opportunity_history_success_budget * 3,
                            effective_opportunity_success_budget + opportunity_history_success_budget,
                        )
                    else:
                        break
                effective_history_success_budget = min(
                    len(prefiltered), holding_history_success_budget + effective_opportunity_success_budget,
                )
                max_history_attempts = min(
                    len(prefiltered), effective_history_success_budget * MAX_HISTORY_ATTEMPT_MULTIPLIER,
                )
            remaining_success = effective_opportunity_success_budget - opportunity_history_succeeded
            remaining_attempts = min(
                max_history_attempts - history_attempted,
                effective_opportunity_success_budget * MAX_HISTORY_ATTEMPT_MULTIPLIER
                - (queue_index - holding_history_success_budget),
            )
            if remaining_success <= 0 or remaining_attempts <= 0:
                break
            batch_size = min(MAX_HISTORY_FETCH_WORKERS, remaining_success, remaining_attempts, len(prefiltered) - queue_index)
            if active_early_extension_end is not None:
                batch_size = min(batch_size, active_early_extension_end - queue_index)
        batch = prefiltered[queue_index:queue_index + batch_size]
        queue_index += batch_size
        history_attempted += len(batch)

        resolved: dict[str, tuple[list[dict[str, Any]], str, bool, bool]] = {}
        errors: dict[str, Exception] = {}
        if history_by_code is not None or batch_size == 1:
            for row in batch:
                code = str(row["code"])
                try:
                    resolved[code] = resolve_history(row)
                except Exception as exc:
                    errors[code] = exc
        else:
            with ThreadPoolExecutor(max_workers=MAX_HISTORY_FETCH_WORKERS, thread_name_prefix="etf-discovery-history") as executor:
                futures = {executor.submit(resolve_history, row): str(row["code"]) for row in batch}
                for future in as_completed(futures):
                    code = futures[future]
                    try:
                        resolved[code] = future.result()
                    except Exception as exc:
                        errors[code] = exc

        # Consume completed work strictly in original queue order. Completion
        # order must never become a hidden ranking or change candidate identity.
        for row in batch:
            code = str(row["code"])
            if code in errors:
                failures.append({"code": code, "error": str(errors[code])[-300:]})
                continue
            history, history_source, reused, repair_attempted = resolved[code]
            if reused:
                history_reused += 1
            if repair_attempted:
                history_repair_attempted += 1
            if history_by_code is None and (history_source == "VALIDATED_EXISTING_HISTORY" or history_source.endswith("_BOUNDED_REPAIR")):
                node_history[code] = history
                snapshot_dirty = True
                if maintenance_enabled and (row.get("_discovery_quote_time") or {}).get("status")=="DIRECTIONAL_ELIGIBLE":
                    proof=_fresh_pit_feature_history(row,(history,),feature_dates).get("_pit_completed_features") or {}
                    if proof.get("status")=="CONFIRMED":
                        provider_repair_receipts[code]={"target_date":required_history_end_date,
                            "attempted_at_beijing":datetime.now(BEIJING).isoformat(timespec="microseconds"),
                            "status":"CONFIRMED" if proof.get("sample_count",0)>=MIN_HISTORY else "SHORT_HISTORY",
                            "source":history_source,"sample_count":proof.get("sample_count"),
                            "reference_prev_close":row.get("prev_close"),"history_digest":maintenance.digest(history)}
            history_succeeded += 1
            if code not in held_codes:
                opportunity_history_succeeded += 1
            if row.get("_active_early_extension"):
                active_early_extension_succeeded += 1
            effective_row = row
            if feature_dates and (history_by_code is None or quote_snapshot):
                validated_input = {k: v for k, v in row.items() if k != "_dated_repair_lead"}
                enriched = _pit_feature_history(validated_input, (history,), feature_dates)
                if enriched is not validated_input:
                    effective_row = {**enriched, "_discovery_information_classes": _information_classes(enriched, broad_median)}
                elif row.get("_pit_completed_features") or row.get("_dated_repair_lead"):
                    clean = {k: v for k, v in validated_input.items() if not k.startswith("_low_cost_") and k != "_pit_completed_features"}
                    effective_row = {**clean, "_discovery_information_classes": _information_classes(clean, broad_median)}
            if active_research and code not in held_codes:
                # Network repair produces reusable facts only, not trade-admission decisions.
                repaired_research_rows[code] = effective_row
                history_validation_audit.append({
                    "code": code, "name": row.get("name"), "sample_count": len(history),
                    "gate_status": "RESEARCH_PROVIDER_EVIDENCE_READY",
                    "completed_session_features": effective_row.get("_pit_completed_features") or {},
                    "queue_position": row.get("_queue_position"),
                    "validation_competition_lane": "ACTIVE_RESEARCH_MISSING_PROVIDER",
                    "history_source": history_source, "rejection_reasons": [],
                })
                continue
            displaced = row.get("_pullback_displaced_code")
            pullback = _continuation_pullback_evidence(row, history, market_date, pullback_dates) if displaced else None
            pullback_fallback_applied = bool(pullback and _effective_completed_r60(effective_row) is None)
            if pullback_fallback_applied:
                effective_row = {**effective_row, "return_60d_pct": pullback["completed_return_60d_pct"]}
            time_proof = row.get("_discovery_quote_time") or {}
            reference_only = time_proof.get("status") == "REFERENCE_ONLY"
            if reference_only:
                effective_row = {**effective_row, "price": None, "change_pct": None,
                                 "high": None, "low": None, "open": None, "amount": None,
                                 "_discovery_information_classes": []}
            effective_row = {**effective_row, "_peer_context": _peer_context(effective_row, peer_cohort)}
            audit = _candidate_gate_audit(
                effective_row, history, required_history_end_date, review_only=code in held_codes
            )
            if displaced:
                audit["continuation_pullback_validation"] = {"displaced_code": displaced, "evidence": pullback}
            audit.update({
                "queue_position": row.get("_queue_position"),
                "unified_opportunity_rank": row.get("_unified_opportunity_rank"),
                "competition_bucket": row.get("_queue_competition_bucket"),
                "validation_competition_lane": row.get("_validation_competition_lane"),
                "exposure_key": _exposure_key(row),
                "queue_information_classes": row.get("_discovery_information_classes") or [],
                "dated_repair_lead": row.get("_dated_repair_lead"),
                "active_early_extension": bool(row.get("_active_early_extension")),
                "base_validation_competition_lane": row.get("_base_validation_competition_lane"),
                "active_early_extension_evidence": row.get("_active_early_extension_evidence"),
            })
            item = _candidate(
                effective_row, history, required_history_end_date,
                _management_review_contract(code, managed_codes, held_codes),
                review_only=code in held_codes,
            )
            if reference_only:
                audit["quote_time_evidence"] = time_proof
                audit["rejection_reasons"] = list(audit.get("rejection_reasons") or []) + ["current_directional_quote_unverified"]
            if item:
                audit["gate_status"] = (
                    "ACCEPTED_HOLDING_REVIEW"
                    if code in held_codes
                    else audit["gate_status"]
                )
            history_validation_audit.append(audit)
            if item and code not in held_codes and not _has_independent_candidate_basis(audit):
                item = None
                audit["gate_status"] = "REJECTED_CURRENT_SIGNAL_ONLY"
                audit["rejection_reason"] = "当日强势、轮动或恢复信号缺少独立历史/状态依据"
            if item:
                if time_proof:
                    item["discovery_spot"]["quote_time_evidence"] = time_proof
                if audit.get("completed_session_features"):
                    item["completed_session_features"] = audit["completed_session_features"]
                if audit.get("research_path_evidence"):
                    item["research_path_evidence"] = audit["research_path_evidence"]
                if audit.get("active_early_evidence"):
                    item["active_early_evidence"] = audit["active_early_evidence"]
                item["active_early_extension"] = bool(row.get("_active_early_extension"))
                item["opportunity_maturity"] = (
                    "ESTABLISHED_TREND" if "PERSISTENT_TREND" in (audit.get("state_confirmation") or [])
                    else "EARLY_STRUCTURE" if audit.get("active_early_evidence") else "OTHER_VERIFIED_STRUCTURE")
                item["startup_lane_semantics"] = "POSITIVE_FEEDBACK_VALIDATION_CLUE_NOT_PROOF_OF_NEW_TREND"
                if reference_only and code in held_codes:
                    item["_holding_review_only"] = True
                    item["default_recommendation"] = None
                    item["recommendation_status"] = "HOLDING_REVIEW_ONLY"
                    item["discovery_spot"]["reference_price"] = row.get("price")
                    item["discovery_spot"]["reference_change_pct"] = row.get("change_pct")
                if pullback_fallback_applied:
                    item["discovery_spot"]["return_60d_pct"] = row.get("return_60d_pct")
                    item["admission_basis"]["completed_return_60d_evidence"] = pullback
                item["history_source"] = history_source
                if code not in held_codes:
                    states = set(audit.get("state_confirmation") or [])
                    trends = audit.get("volume_amount_trend") or {}
                    gate_status = str(audit.get("gate_status") or "")
                    route_score = 40.0 if gate_status == "ACCEPTED_FULL_HISTORY_CANDIDATE" else 25.0 if gate_status == "ACCEPTED_EARLY_OBSERVATION_INPUT" else 15.0
                    history_score = min(25.0, 25.0 * len([x for x in history if str(x.get("date") or "") <= required_history_end_date]) / max(1, MIN_HISTORY))
                    state_score = 20.0 if states & {"PERSISTENT_TREND", "TREND_CHANGE", "RECOVERY_BREAKOUT"} else 10.0
                    volume_score = 15.0 if not any((trends.get(k) or {}).get("trend") == "CONTRACTING" for k in ("volume", "amount")) else 0.0
                    item["candidate_quality_score"] = round(route_score + history_score + state_score + volume_score, 6)
                    # This is the post-validation quality used for final candidate
                    # ordering; validation priority only allocates scarce history work.
                    item["validation_quality_score"] = item["candidate_quality_score"]
                    item["candidate_quality_basis"] = "history_gate_route_plus_sample_depth_plus_state_confirmation_plus_volume_stability"
                item_code = str(item.get("code") or "")
                if row.get("_economic_opportunity_evidence"):
                    item["economic_opportunity_evidence"] = row["_economic_opportunity_evidence"]
                guard = row.get("_product_evidence_guard") or {}
                if guard.get("status") == "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED" and item_code not in held_codes:
                    item["price_evidence"] = guard
                    item["default_recommendation"] = None
                    item["recommendation_status"] = "OBSERVATION_ONLY"
                    item["recommendation_boundary"] = "场内价格可观测，但底层资产反馈未确认；不得将场内涨幅作为机会确认。"
                item["management_identity"] = "MANAGED" if item_code in managed_codes else None
                classes = set(audit.get("information_classes") or [])
                active_paths = sorted(classes & {
                    "ACTIVE_RECOVERY",
                    "MEDIUM_REPAIR_PULLBACK",
                    "WEAK_REPAIR_STABILIZATION",
                    "ACTIVE_CONTINUATION",
                    "ACTIVE_ROTATION_DIFFUSION",
                    "NEW_RELATIVE_DIVERGENCE",
                    "STRUCTURAL_CHANGE",
                    "SHORT_HISTORY_CURRENT_CHANGE",
                })
                if audit.get("active_early_evidence"):
                    active_paths.append(audit["active_early_evidence"]["path"])
                if "PERSISTENT_TREND" in set(audit.get("state_confirmation") or []):
                    active_paths.append("PERSISTENT_TREND")
                item["active_return_paths"] = sorted(set(active_paths))
                item["active_return_status"] = (
                    "CONFIRMED" if str(audit.get("gate_status") or "") == "ACCEPTED_FULL_HISTORY_CANDIDATE"
                    else "EMERGING" if str(audit.get("gate_status") or "") == "ACCEPTED_EARLY_OBSERVATION_INPUT"
                    else "UNCONFIRMED"
                )
                item["candidate_selection_tier"] = (
                    "QUALIFIED" if item["active_return_status"] == "CONFIRMED"
                    else "EARLY" if item["active_return_status"] == "EMERGING"
                    else "WATCH_ONLY"
                )
                # Persist the same low-cost queue evidence used for validation
                # so the final candidate projection remains fully auditable.
                item["validation_competition_lane"] = row.get("_validation_competition_lane")
                item["queue_position"] = row.get("_queue_position")
                item["unified_opportunity_rank"] = row.get("_unified_opportunity_rank")
                item["competition_bucket"] = row.get("_queue_competition_bucket")
                item["opportunity_quality_score"] = row.get("_unified_opportunity_quality_score")
                item["validation_priority_score"] = row.get("_validation_priority_score")
                item["exposure_key"] = _exposure_key(row)
                item["discovery_semantic"] = (
                    "NODE_LOCAL_ALL_MARKET_OPPORTUNITY_SIGNAL_FOR_EXISTING_MANAGED_ETF"
                    if item_code in managed_codes
                    else "NODE_LOCAL_OBSERVATION_EVALUATION_INPUT"
                )
                if item_code in held_codes:
                    # An admitted holding remains a held-position review,
                    # never a new Discovery candidate or a candidate-limit seat.
                    item["object_role"] = "HOLDING"
                    item["category"] = "HOLDING_EVIDENCE_REVIEW"
                    item["eligibility"] = "HOLDING_REVIEW_ONLY"
                    item["evaluation_status"] = ("DISCOVERY_ADMITTED" if not item.get("_holding_review_only")
                                                 else "HOLDING_EVIDENCE_ONLY")
                    item["sell_conclusion"] = "NO_SELL_CONCLUSION"
                    item["default_recommendation"] = None
                    item["recommendation_status"] = "HOLDING_REVIEW_ONLY"
                    item["discovery_semantic"] = "HOLDING_EVIDENCE_REVIEW"
                    item["candidate_selection_tier"] = None
                    item["_holding_review_only"] = True
                    holding_evidence_by_code[item_code] = item
                else:
                    candidates.append(item)
    close_reference = _broad_close_reference(broad, quote_snapshot or {}, market_date) if history_by_code is None and not probe_held_only else None
    elapsed = round(time.monotonic() - started, 3)
    warmup_attempts={}
    warmup_audit={"status":"NOT_REQUESTED"}
    if maintenance_enabled:
        # Do not repeat failed validation work in the extra cache window.
        tried={str(r.get("code") or "") for r in prefiltered[:history_attempted]}
        warmup_rows=([r for r in _research_inputs(broad) if str(r.get("code") or "") not in held_codes and r["_research_economic_eligible"]]
                     if active_research else [r for r in prefiltered if str(r.get("code") or "") not in held_codes])
        warmup_attempts,warmup_audit=_warm_price_history_backlog(
            root,market_date,str((quote_snapshot or {}).get("node") or ""),warmup_rows,seeds,packets,
            feature_dates,required_history_end_date,node_history,pulse_rotation_slot,already_attempted=tried)
    if history_by_code is None and (snapshot_dirty or close_reference or warmup_attempts):
        persist_discovery_history_snapshot(root, market_date, node_history, close_reference,{**provider_repair_receipts,**warmup_attempts})
    # Validation priority only decides who receives bounded history work.
    # Candidate admission is expressed by evidence tier and active-return paths;
    # legacy quality fields remain diagnostic-only and never determine order.
    active_result = None
    research_trace = None
    if active_research:
        final_rows = []
        for raw in broad:
            code = str(raw.get("code") or "")
            row = repaired_research_rows.get(code, raw)
            # Newly acquired true history can increase the same-node research
            # coverage immediately; warmup no longer waits for a later pulse.
            fresh_history = node_history.get(code)
            if fresh_history:
                validated = _fresh_pit_feature_history(raw, (fresh_history,), feature_dates)
                if (validated.get("_pit_completed_features") or {}).get("status") == "CONFIRMED":
                    row = validated
            final_rows.append(_research_row(row))
        active_result = build_active_return_discovery(
            final_rows, market_date=market_date, path_feedback=learning.get("paths"),
            historical_samples=learning.get("samples"), pulse_slot=pulse_rotation_slot,
            max_highlights=ACTIVE_RETURN_RESEARCH_HIGHLIGHTS,
        )
        by_code = {str(x.get("code")): x for x in final_rows}
        research_objects = {str(x.get("code")): x for x in active_result.get("objects") or []}
        highlighted = {str(x.get("code")): x for x in active_result.get("highlights") or []}
        # Research priority remains strictly market/account independent.
        # The existing formal handoff has a separate presentation allowance;
        # holdings already receive their own review, so carry on down the
        # exact same priority order instead of spending a new-object slot.
        candidates = []
        for h in active_result.get("priority_order") or []:
            for code in [str(h.get("code")), *(str(v) for v in (h.get("alternate_proxy_codes") or []))]:
                if (code in held_codes or code not in by_code or code not in research_objects
                        or (by_code[code].get("_discovery_quote_time") or {}).get("status") != "DIRECTIONAL_ELIGIBLE"
                        or not by_code[code].get("_research_economic_eligible")):
                    continue
                # Alternate is already a genuine same-path engine record,
                # not a synthetic conversion of a held ETF.
                if not any(p.get("path") == h.get("path") for p in research_objects[code].get("paths") or []):
                    continue
                chosen = {**h, "code": code}
                if code != str(h.get("code")):
                    chosen["selection_reason"] = "SAME_PATH_NONHOLDING_PROXY_HANDOFF"
                    chosen.pop("path_comparison_values",None)  # original proxy comparator is not the alternate's fact
                candidates.append(_research_candidate(by_code[code], research_objects[code], chosen, managed_codes))
                break
            if len(candidates) >= ACTIVE_RETURN_RESEARCH_HIGHLIGHTS:
                break
        published_codes = {x["code"] for x in candidates}
        trace_rows = []
        for code, raw in by_code.items():
            obj = research_objects.get(code) or {}
            proof = raw.get("_pit_completed_features") or {}
            features = dict(obj.get("features") or {})
            features["anchor_amount"] = _num(raw.get("amount"))
            paths = [p.get("path") for p in obj.get("paths") or [] if isinstance(p, dict) and p.get("path")]
            trace_rows.append({
                "code": code, "name": raw.get("name"), "exposure_key": raw.get("exposure_key"),
                "features": features, "paths": paths, "path_frontier": obj.get("path_frontier") or {},
                "validated": obj.get("status") == "OBSERVABLE_RESEARCH",
                "candidate": code in highlighted,  # research highlight, account independent
                "formal_handoff_candidate": code in published_codes, "held": code in held_codes, "is_holding": code in held_codes,
                "economic_eligible": raw["_research_economic_eligible"],
                "reason": ("RESEARCH_HIGHLIGHT" if code in highlighted else
                           "ECONOMIC_SCOPE_EXCLUDED" if not raw["_research_economic_eligible"] else
                           (obj.get("not_highlighted_reason") or "VALID_PATH_NOT_HIGHLIGHTED") if paths else
                           "NO_PATH_MATCH" if obj.get("status") == "OBSERVABLE_RESEARCH" else
                           str(obj.get("status") or "RESEARCH_EVIDENCE_UNAVAILABLE")),
                "price": _num(raw.get("price")), "quote_time_evidence": raw.get("_discovery_quote_time") or {},
            })
        research_trace = {"objects": trace_rows, "coverage_status": "PENDING",
                          "semantics": "POINT_IN_TIME_ALL_MARKET_RESEARCH_STAGE_NOT_TRADE_PERMISSION"}
    else:
        candidates.sort(key=_candidate_order_key)
    for item in candidates:
        item["final_candidate_rank"] = None
        item["final_candidate_quality_score"] = None
    active_early_capacity_omitted = [item["code"] for item in candidates[MAX_OBSERVATION_CANDIDATES:]
                                      if item.get("active_early_extension")]
    if not active_research:
        candidates = candidates[:MAX_OBSERVATION_CANDIDATES]
    # Remove legacy composite score fields from the formal Discovery surface.
    # Active-return evidence tiers and paths are the only candidate semantics.
    legacy_score_fields = {
        "candidate_quality_score",
        "validation_quality_score",
        "final_candidate_quality_score",
        "final_candidate_rank",
        "opportunity_quality_score",
        "validation_priority_score",
    }
    for item in candidates:
        for field in legacy_score_fields:
            item.pop(field, None)

    # Preserve a separate, read-only review record for every held ETF. A held
    # ETF that is not admitted as a new Discovery candidate must remain visible
    # as evaluated/not-admitted; it must never disappear and must never be
    # converted into a sell conclusion by Discovery alone.
    broad_by_code = {
        str(item.get("code") or ""): item
        for item in broad
        if str(item.get("code") or "")
    }
    holding_reviews = []
    for code in sorted(held_codes):
        evidence_only = holding_evidence_by_code.get(code)
        if evidence_only:
            review = dict(evidence_only)
            review.pop("_holding_review_only", None)
        else:
            source_row = broad_by_code.get(code) or {}
            review = {
                "code": code,
                "name": str(source_row.get("name") or source_row.get("provider_name") or code),
                "object_role": "HOLDING",
                "evaluation_status": "NOT_ADMITTED_BY_DISCOVERY",
                "data_availability": "NOT_CONFIRMED",
                "sell_conclusion": "NO_SELL_CONCLUSION",
                "reason": "当前持仓未进入本批次Discovery正式候选；这不等同于结构失效或卖出资格。",
                "management_review": _management_review_contract(code, managed_codes, held_codes),
                "holding_review_rule": "仅MASTER Formal Decision可结合持仓事实、固定止盈止损和资本竞争形成最终继续持有、减仓或退出判断。",
            }
        holding_reviews.append(review)
    # A broad snapshot with no prefiltered objects is not a completed empty
    # Discovery. It means the current node did not provide enough executable
    # fields to start the required historical validation, so it must remain
    # visibly degraded and must not be consumed as a legal empty set.
    empty_reason = ""
    if not broad:
        empty_reason = "BROAD_QUOTES_UNAVAILABLE"
    elif not prefiltered:
        empty_reason = "NO_ELIGIBLE_OBJECTS_FOR_HISTORY_VALIDATION"
    fallback_quote_coverage_complete = True
    if "requested_identity_count" in broad_source_meta:
        requested_quotes = int(broad_source_meta.get("requested_identity_count") or 0)
        returned_quotes = int(broad_source_meta.get("tencent_quote_count") or 0)
        reconciled_quotes = int(broad_source_meta.get("reconciled_count") or 0)
        fallback_quote_coverage_complete = (
            requested_quotes > 0
            and requested_quotes == returned_quotes == reconciled_quotes == len(broad)
            and int(broad_source_meta.get("tencent_failed_batch_count") or 0) == 0
            and broad_source_meta.get("identity_catalog_status") not in {"UNVERIFIED", "PREVIOUS_IDENTITY_ONLY", "SUPPLEMENTAL_IDENTITY_ONLY"}
        )
    history_validation_status = (
        "UNAVAILABLE" if not prefiltered or history_succeeded == 0
        else "COMPLETE" if history_succeeded == len(prefiltered) and not failures
        else "PARTIAL"
    )
    history_validation_coverage_ratio = (
        round(history_succeeded / len(prefiltered), 4) if prefiltered else 0.0
    )
    history_validation_attempted_coverage_ratio = (
        round(history_attempted / len(prefiltered), 4) if prefiltered else 0.0
    )
    history_validation_unattempted_count = max(0, len(prefiltered) - history_attempted)
    # PARTIAL describes an unfinished or degraded validation window, not the
    # intentional bounded share of the full prefilter.  A finite-budget window
    # is complete once its effective success budget and fallback rounds finish.
    history_validation_window_complete = (
        bool(prefiltered)
        and (
            (history_succeeded >= effective_history_success_budget or
             opportunity_history_succeeded >= effective_opportunity_success_budget)
            or history_attempted >= len(prefiltered)
        )
        and not failures
        and fallback_quote_coverage_complete
        and bool(directional)
        and unverified_directional_count == 0
    )
    coverage_status = (
        "UNAVAILABLE" if not broad else "INCOMPLETE" if not prefiltered
        else (
            "UNAVAILABLE" if history_succeeded == 0
            else "COMPLETE" if history_validation_window_complete
            else "PARTIAL"
        )
    )
    if active_research and research_trace is not None:
        rows = research_trace["objects"]
        eligible_rows = [r for r in rows if r["economic_eligible"] and r["quote_time_evidence"].get("status") == "DIRECTIONAL_ELIGIBLE"]
        available = sum(r["validated"] for r in eligible_rows)
        coverage_status = ("UNAVAILABLE" if not broad or not available else
                           "COMPLETE" if available == len(eligible_rows) and fallback_quote_coverage_complete
                           and not unverified_directional_count and not failures else "PARTIAL")
        research_trace["coverage_status"] = coverage_status
        empty_reason = ("BROAD_QUOTES_UNAVAILABLE" if not broad else
                        "RESEARCH_HISTORY_UNAVAILABLE" if not available else
                        "PARTIAL_RESEARCH_NO_HIGHLIGHT" if not candidates and coverage_status!="COMPLETE" else "")
    path_counts = {
        path: sum(1 for item in prefiltered if path in (item.get("_discovery_information_classes") or []))
        for path in ("CONTINUATION_PATH", "RECOVERY_PATH", "ROTATION_DIFFUSION_PATH")
    }
    unvalidated_path_counts = {
        path: sum(1 for item in prefiltered[history_attempted:] if path in (item.get("_discovery_information_classes") or []))
        for path in ("CONTINUATION_PATH", "RECOVERY_PATH", "ROTATION_DIFFUSION_PATH")
    }
    validation_attempted_rows = prefiltered[:history_attempted]
    validation_lane_counts = {
        lane: sum(1 for item in validation_attempted_rows if item.get("_validation_competition_lane") == lane)
        for lane in sorted({item.get("_validation_competition_lane") for item in prefiltered} - {None})
    }
    validation_theme_counts = {
        tag: sum(1 for item in validation_attempted_rows if tag in _theme_audit_tags(item))
        for tag in sorted({tag for item in prefiltered for tag in _theme_audit_tags(item)})
    }
    return {
        "schema_version": "1.0", "status": "READY" if coverage_status == "COMPLETE" else "DEGRADED",
        "generated_at_beijing": generated, "market_date": market_date,
        "required_history_end_date": required_history_end_date,
        "source": "HITHINK_PRIMARY_TENCENT_QUOTES_EASTMONEY_SUPPLEMENTAL_VALIDATION_PLUS_VERIFIED_NODE_OVERLAY_AND_BOUNDED_HISTORY_REPAIR",
        "identity_catalog": broad_source_meta.pop("identity_catalog", None),
        "broad_source_reconciliation": broad_source_meta,
        "product_evidence_audit": [
            {"code": row["code"], "holding_review_preserved": row["code"] in held_codes, **row["_product_evidence_guard"]}
            for row in broad if row.get("_product_evidence_guard")
        ] + [
            {"code": row["code"], "holding_review_preserved": row["code"] in held_codes,
             "status": "INDEPENDENT_SWING_EVIDENCE_PRESENT", **row["_economic_opportunity_evidence"]}
            for row in broad if row.get("_economic_opportunity_evidence") and not row.get("_product_evidence_guard")
        ],
        "source_role": "DISCOVERY_ONLY; formal trade decision remains MASTER-owned",
        "completed_close_feature_capture_count": len((close_reference or {}).get("bars") or {}),
        "feature_boundary": "PIT same-provider completed sessions; broad close cache is reference evidence only, never full history or executable price",
        "probe_held_only": probe_held_only,
        "broad_universe_count": len(broad),
        "directional_quote_eligible_count": len(directional),
        "directional_quote_reference_only_count": len(broad) - len(directional),
        "unverified_directional_quote_count": unverified_directional_count,
        "managed_identity_count": sum(1 for x in broad if x.get("code") in managed_codes),
        "held_identity_count": sum(1 for x in broad if x.get("code") in held_codes),
        "managed_excluded_count": 0,
        "history_prefilter_count": len(prefiltered), "candidate_count": len(candidates),
        **({
            "research_trace": research_trace,
            "research_highlights": (active_result or {}).get("highlights") or [],
            "research_scan": {**{k: v for k, v in (active_result or {}).items() if k not in {"objects", "highlights"}},
                              "highlight_count": len((active_result or {}).get("highlights") or []),
                              "formal_handoff_count": len(candidates),
                              "local_history_ready_objects": sum(r["validated"] for r in research_trace["objects"]),
                              "nonholding_local_history_ready_objects": sum(r["validated"] and not r["held"] for r in research_trace["objects"]),
                              "nonholding_full_provider_history_ready_objects": sum(
                                  x.get("status")=="OBSERVABLE_RESEARCH" and str(x.get("code")) not in held_codes
                                  and (x.get("features") or {}).get("feature_status")=="CONFIRMED"
                                  and (x.get("features") or {}).get("sample_count",0)>=MIN_HISTORY
                                  for x in (active_result or {}).get("objects") or []),
                              "provider_repair_scope":"MISSING_EVIDENCE_ONLY",
                              "network_repair_attempt_limit": ACTIVE_RETURN_NETWORK_ATTEMPTS,
                              "learning_status": learning.get("status"),
                              "research_coverage_status": coverage_status,
                              "semantics": "CACHE_SCAN_NOT_BOUNDED_BY_PROVIDER_OR_FORMAL_TRADE_GATE"},
        } if active_research and research_trace is not None else {}),
        "pulse_rotation_slot": pulse_rotation_slot,
        "low_cost_path_counts": path_counts,
        "unvalidated_low_cost_path_counts": unvalidated_path_counts,
        "low_cost_path_semantics": ("LEGACY_PATH_COUNTERS_NOT_USED_FOR_ACTIVE_RESEARCH_SELECTION; SEE_RESEARCH_SCAN" if active_research else "PATH_LABELS_ONLY; NONEMPTY_ACTIVE_LANES_INTERLEAVE_INDEPENDENT_EXPOSURES; UNSEEN_HISTORY_TIE_BREAK_ONLY_WITHIN_EQUIVALENT_EVIDENCE; NO_COMPOSITE_SCORE"),
        "history_validation_status": history_validation_status,
        "history_validation_prefilter_count": len(prefiltered),
        "history_validation_quantity_scope": "PROVIDER_ACQUISITION_AND_HOLDING_REVIEW_ONLY_NOT_RESEARCH_SCAN" if active_research else "LEGACY_BOUNDED_VALIDATION",
        "history_validation_attempted_coverage_ratio": history_validation_attempted_coverage_ratio,
        "history_validation_coverage_ratio": history_validation_coverage_ratio,
        "history_validation_unattempted_count": history_validation_unattempted_count,
        "validation_competition_audit": {
            "semantics": "READ_ONLY_RESOURCE_ALLOCATION_AUDIT; NOT_A_SCORE_OR_TRADE_GATE",
            "attempted_lane_counts": validation_lane_counts,
            "attempted_theme_tag_counts": validation_theme_counts,
            "attempted_objects": history_attempted,
            "attempted_nonholding_objects": sum(1 for item in validation_attempted_rows if str(item.get("code") or "") not in held_codes),
            "attempted_distinct_nonholding_codes": len({str(item.get("code") or "") for item in validation_attempted_rows if str(item.get("code") or "") not in held_codes}),
            "unattempted_objects": max(0, len(prefiltered) - history_attempted),
            "lane_interleaving_enabled": True,
            "exposure_proxy_interleaving_enabled": True,
            "theme_competition_before_history_validation": "PARTIAL_EXPOSURE_PROXY_ONLY",
        },
        "holding_history_success_budget": holding_history_success_budget,
        "holding_history_budget_semantics": "UNBOUNDED_BY_DISCOVERY_OPPORTUNITY_CAP; ALL_HELD_OBJECTS_INCLUDED",
        "holding_signal_reuse_semantics": "REUSE_SAME_NODE_HISTORY; NO_ADDITIONAL_MARKET_SNAPSHOT_REQUEST",
        "opportunity_history_success_budget": opportunity_history_success_budget,
        "opportunity_history_budget_semantics": "MISSING_PROVIDER_REQUEST_RESOURCE_ONLY_LOCAL_RESEARCH_UNBOUNDED" if active_research else "LEGACY_VALIDATION_SUCCESS_SEATS",
        "opportunity_history_succeeded_count": opportunity_history_succeeded,
        "effective_opportunity_history_success_budget": effective_opportunity_success_budget,
        "opportunity_queue_excludes_holdings": True,
        "history_success_budget": history_success_budget, "effective_history_success_budget": effective_history_success_budget,
        "fallback_validation_rounds": fallback_validation_rounds,
        "history_maintenance": warmup_audit,
        "active_early_validation_extension": {
            "max_additional_distinct_attempts": 0 if active_research else MAX_ACTIVE_EARLY_EXTRA_ATTEMPTS,
            "selected_codes": active_early_extension_codes,
            "succeeded_count": active_early_extension_succeeded,
            "candidate_capacity_omitted_codes": active_early_capacity_omitted,
            "semantics": ("REPLACED_BY_ALL_CACHE_RESEARCH_AND_BOUNDED_MISSING_PROVIDER_ATTEMPTS" if active_research else "BASE_12_UNCHANGED; EVIDENCED_DISTINCT_UNATTEMPTED_ONLY; NO_RESERVED_SEAT; ZERO_CANDIDATE_FALLBACK_MAX_36_UNCHANGED"),
        },
        "history_attempt_cap": max_history_attempts, "history_fetch_workers": MAX_HISTORY_FETCH_WORKERS,
        "history_attempted_count": history_attempted, "history_succeeded_count": history_succeeded,
        "history_reused_count": history_reused, "history_repair_attempted_count": history_repair_attempted,
        "history_failure_count": len(failures), "history_elapsed_seconds": elapsed,
        "history_validation_audit": history_validation_audit,
        "history_validation_audit_summary": {
            "attempted": len(history_validation_audit),
            "accepted": sum(1 for item in history_validation_audit if str(item.get("gate_status") or "").startswith("ACCEPTED")),
            "rejected": sum(1 for item in history_validation_audit if str(item.get("gate_status") or "").startswith("REJECTED")),
            "other_review_only": sum(1 for item in history_validation_audit if not str(item.get("gate_status") or "").startswith(("ACCEPTED", "REJECTED"))),
            "fetch_failed": len(failures),
            "rejection_reasons": {
                reason: sum(1 for item in history_validation_audit if reason in (item.get("rejection_reasons") or []))
                for reason in sorted({
                    reason
                    for item in history_validation_audit
                    for reason in (item.get("rejection_reasons") or [])
                })
            },
        },
        "history_validation_unattempted_objects": [
            {
                "code": str(item.get("code") or ""),
                "name": str(item.get("name") or ""),
                "information_classes": list(item.get("_discovery_information_classes") or []),
                "completed_feature_status": (item.get("_pit_completed_features") or {}).get("status") or "UNAVAILABLE",
                "dated_repair_lead_as_of": (item.get("_dated_repair_lead") or {}).get("as_of"),
                "theme_audit_tags": _theme_audit_tags(item),
                "queue_position": item.get("_queue_position"),
                "unified_opportunity_rank": item.get("_unified_opportunity_rank"),
                "competition_bucket": item.get("_queue_competition_bucket"),
                "validation_competition_lane": item.get("_validation_competition_lane"),
                "opportunity_quality_score": item.get("_unified_opportunity_quality_score"),
                "exposure_key": _exposure_key(item),
            }
            for item in prefiltered[history_attempted:]
        ],
        "theme_coverage_audit": {
            "scope": "BROAD_UNIVERSE_READ_ONLY_HINTS",
            "not_a_qualification_gate": True,
            "tags": {
                tag: [
                    {"code": str(item.get("code") or ""), "name": str(item.get("name") or "")}
                    for item in broad if tag in _theme_audit_tags(item)
                ]
                for tag in (
                    "创业板算力_AI", "算力", "人工智能",
                    "云计算_数据中心", "通信", "半导体设备"
                )
            },
        },
        "empty_reason": empty_reason,
        "latency_observability": {
            "broad_acquisition_elapsed_seconds": broad_elapsed,
            "prefilter_elapsed_seconds": prefilter_elapsed,
            "history_validation_elapsed_seconds": elapsed,
            "measurement_role": "OBSERVABILITY_ONLY_NOT_DECISION_GATE",
        },
        "coverage_status": coverage_status,
        "history_failures": failures, "candidates": candidates, "holding_reviews": holding_reviews,
        "observation_capacity": ({"allowed_min": 0, "research_highlight_display_resource": ACTIVE_RETURN_RESEARCH_HIGHLIGHTS,
                                  "scan_scope": "ALL_LEGAL_AVAILABLE_EVIDENCE", "not_trade_gate": True}
                                 if active_research else {"target_typical": "5-10", "allowed_min": 0, "resource_protection_max": MAX_OBSERVATION_CANDIDATES}),
        "selection_contract": ({
            "all_market_boundary": True, "no_hidden_score": True,
            "prefilter": "All available legal PIT market evidence is scanned; only missing provider evidence competes for network requests.",
            "final_ingress": "Distinct independent research paths; historical T+5 and T+10 evidence only from mature observations; highlight cap is presentation, not discovery or trading eligibility.",
            "no_trade_qualification": True, "no_direction_or_volatility_quota": True,
        } if active_research else {
            "all_market_boundary": True,
            "no_gain_ranking": True,
            "no_hidden_score": True,
            "prefilter": "single broad cross-section; verified effective quote time and minimum executability; active evidence lanes and independent exposure proxies interleave; no return ranking; unseen-history and pulse rotation apply only within equivalent evidence, baseline is fallback",
            "final_ingress": "history budget counts successful evidence acquisition, with a bounded attempt cap; provider failure is explicit, does not consume a successful-evidence seat, and does not convert successful peers into legal capital competitors",
        }),
        "decision_boundary": "发现对象是本节点临时主动收益研究输入，不是第三种ETF身份；正式机会与交易判断由MASTER独立完成。只有广域、有效行情和合法历史证据覆盖完整时，零候选才是完整的零发现；缺口显式降级。",
        "hyperliquid_contribution": hyperliquid_contribution,
    }

