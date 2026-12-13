"""Tracks when each account was last optimized, so a repeat "optimize" request
can be checked against a cooldown instead of blindly re-running.

Default cooldown is 24h -- the daily cadence decided on 2026-12-13 (see
MEMORY.md / conversation history): Meta's own automated safeguards were
turned off in the move to manual Ads Manager, so nothing else is watching
these campaigns between checks, but the thresholds that actually drive a
good decision (a trustworthy ROAS read, a confident per-ad kill) don't move
meaningfully within a few hours either -- so once a day is the right floor.

State lives in optimization_state/<ACCOUNT>.json (same convention as this
project's other per-account state files, e.g. campaign_safeguard_state/).
A human-readable copy also gets appended to logs/optimization/<date>.md,
same convention as logs/campaign-safeguards/<date>.md.

Usage:
    python scripts/optimization_log.py check RF
    python scripts/optimization_log.py record RF "Paused VID - 4 (0.39 ROAS)" [--cooldown-hours 24]
"""
import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "optimization_state"
LOG_DIR = ROOT / "logs" / "optimization"
TZ = ZoneInfo("America/New_York")
DEFAULT_COOLDOWN_HOURS = 24


def _state_path(account: str) -> Path:
    return STATE_DIR / f"{account}.json"


def check_optimization(account: str) -> dict:
    """Returns {'due': bool, 'last_optimized': str|None, 'next_due': str|None, 'summary': str|None}."""
    path = _state_path(account)
    if not path.exists():
        return {"due": True, "last_optimized": None, "next_due": None, "summary": None}
    state = json.loads(path.read_text())
    next_due = datetime.fromisoformat(state["next_due"])
    now = datetime.now(TZ)
    return {
        "due": now >= next_due,
        "last_optimized": state["last_optimized"],
        "next_due": state["next_due"],
        "summary": state.get("summary"),
    }


def record_optimization(account: str, summary: str, cooldown_hours: float = DEFAULT_COOLDOWN_HOURS) -> dict:
    now = datetime.now(TZ)
    next_due = now + timedelta(hours=cooldown_hours)
    state = {
        "last_optimized": now.isoformat(),
        "next_due": next_due.isoformat(),
        "summary": summary,
    }
    STATE_DIR.mkdir(exist_ok=True)
    _state_path(account).write_text(json.dumps(state, indent=2))

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{now.date().isoformat()}.md"
    header = f"# Optimization Log -- {now.date().isoformat()} (America/New_York)\n\n"
    entry = f"### {now.strftime('%H:%M')} ET -- {account}\n{summary}\n\n"
    if log_path.exists():
        log_path.write_text(log_path.read_text() + entry)
    else:
        log_path.write_text(header + entry)
    return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check")
    p_check.add_argument("account")

    p_record = sub.add_parser("record")
    p_record.add_argument("account")
    p_record.add_argument("summary")
    p_record.add_argument("--cooldown-hours", type=float, default=DEFAULT_COOLDOWN_HOURS)

    args = parser.parse_args()

    if args.cmd == "check":
        result = check_optimization(args.account)
        print(json.dumps(result, indent=2))
    elif args.cmd == "record":
        result = record_optimization(args.account, args.summary, args.cooldown_hours)
        print(json.dumps(result, indent=2))
