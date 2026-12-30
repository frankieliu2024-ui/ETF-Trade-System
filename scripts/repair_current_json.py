from __future__ import annotations

import json
import re
from pathlib import Path


def repair(path: Path) -> bool:
    raw = path.read_text(encoding="utf-8")
    if "<<<<<<<" not in raw and "=======" not in raw and ">>>>>>>" not in raw:
        json.loads(raw)
        return False
    start = raw.find("<<<<<<<")
    end = raw.find('  "account_fact_path"', start)
    if start < 0 or end < 0:
        raise SystemExit("CURRENT contains unresolved merge markers")
    block = raw[start:end]
    generated = re.findall(r'  "generated_at":\\s*"([^"]*)"', block)
    synced = re.findall(r'  "account_fact_reference_synced_at":\\s*"([^"]*)"', block)
    if not generated or not synced:
        raise SystemExit("CURRENT conflict block has no recoverable account reference")
    repaired = raw[:start] + f'  "generated_at": "{generated[-1]}",\\n  "account_fact_reference_synced_at": "{synced[-1]}",\\n' + raw[end:]
    json.loads(repaired)
    tmp = path.with_suffix(path.suffix + ".repair.tmp")
    tmp.write_text(repaired, encoding="utf-8")
    tmp.replace(path)
    return True


if __name__ == "__main__":
    print(f"CURRENT repair: {'changed' if repair(Path('data/state/CURRENT.json')) else 'not-needed'}")
