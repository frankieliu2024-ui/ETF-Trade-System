from __future__ import annotations
import json
from datetime import datetime
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
def read(path):
    p = ROOT / path
    if not p.is_file(): raise SystemExit(f"missing required projection: {path}")
    return json.loads(p.read_text(encoding="utf-8"))
def parse(value):
    if not value: return None
    try: return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError: return None
current = read("data/state/CURRENT.json")
health = read("data/state/runtime_health.json")
stock_context = read("data/state/stock_context.json")
market = read("data/state/stock_market_context.json")
expected = str(current.get("latest_snapshot") or "").strip()
if not expected: raise SystemExit("CURRENT has no latest_snapshot")
for name, obj in (("stock_context", stock_context), ("stock_market_context", market)):
    if str(obj.get("source_market_snapshot") or "").strip() != expected:
        raise SystemExit(f"{name} is not bound to CURRENT latest_snapshot")
run_id = str(health.get("workflow_run_id") or "").strip()
source_run = str(market.get("source_workflow_run_id") or "").strip()
if run_id and source_run and run_id != source_run: raise SystemExit("stock_market_context workflow_run_id mismatch")
snapshot = read(expected)
market_date = str(snapshot.get("market_date") or current.get("market_date") or "").strip()
objects = market.get("objects") or {}
if not isinstance(objects, dict) or not objects: raise SystemExit("stock_market_context has no objects")
bad = []
for code, row in objects.items():
    stamp = parse(row.get("as_of_beijing"))
    if stamp is None or stamp.strftime("%Y-%m-%d") != market_date: bad.append(str(code))
if bad: raise SystemExit("stock quote dates are not aligned to current market date: " + ",".join(bad))
print(json.dumps({"status":"PASS","snapshot":expected,"market_date":market_date,"object_count":len(objects)}, ensure_ascii=False))
