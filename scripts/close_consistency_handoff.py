"""Bind the existing consistency run to a verified, published close."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


class NotClose(ValueError):
    """Intraday publication does not request a close audit."""


def close_identity(root: Path, *, read_bytes=None) -> str:
    """Read the identical producer contract from a worktree or frozen commit."""
    if read_bytes is None:
        read_bytes = lambda path: (root / path).read_bytes()

    def read(name):
        return json.loads(read_bytes("data/state/" + name + ".json"))

    current = read("CURRENT")
    if current.get("latest_valid_node") not in {"close", "1500"}:
        raise NotClose("No close acceptance requested for this node.")
    review = read("review_context")
    contract = review.get("close_data_contract") or {}
    reviewed = review.get("current") or {}
    account_bytes = read_bytes("data/state/account_fact.json")
    account = json.loads(account_bytes)
    snapshot = current.get("latest_snapshot")
    date = current.get("market_date")
    if not (
        snapshot and date
        and contract.get("verified_session_close") is True
        and contract.get("latest_snapshot") == snapshot
        and contract.get("market_date") == date
        and contract.get("effective_market_time_beijing") == f"{date}T15:00:00+08:00"
        and all(reviewed.get(key) == current.get(key) for key in (
            "market_date", "latest_snapshot", "latest_valid_node",
            "account_snapshot_id", "account_fact_updated_at",
        ))
        and account.get("updated_at") == current.get("account_fact_updated_at")
        and account.get("account_snapshot_id") == current.get("account_snapshot_id")
    ):
        raise ValueError("Close review, CURRENT and account do not share an exact verified batch.")
    return json.dumps({
        "market_date": date, "snapshot": snapshot,
        "account_fact_sha256": hashlib.sha256(account_bytes).hexdigest(),
    }, sort_keys=True, separators=(",", ":"))


def dispatch_command(sha: str) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected a full published commit SHA.")
    return ["gh", "workflow", "run", "system-consistency.yml", "--ref", "main",
            "-f", f"close_publication_sha={sha}"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dispatch", metavar="PUBLISHED_SHA")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    try:
        identity = close_identity(root)
    except NotClose as exc:
        print(exc, file=sys.stderr)
        return 0 if args.dispatch else 1
    except (OSError, ValueError) as exc:
        print(f"Close acceptance not ready: {exc}", file=sys.stderr)
        return 1
    if args.dispatch:
        command = dispatch_command(args.dispatch)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        if head != args.dispatch:
            raise ValueError("The published commit does not match the producer checkout.")
        subprocess.run(command, cwd=root, check=True)
    else:
        print(identity)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
