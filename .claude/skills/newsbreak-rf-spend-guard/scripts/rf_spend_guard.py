#!/usr/bin/env python
"""Runs on a schedule (see .github/workflows/rf-spend-guard.yml), every 2
hours, against AG's own "AG | RF" NewsBreak account only. User-specified
rule (2026-12-10), deliberately simple and distinct from
newsbreak-campaign-safeguard's own tuned 4-layer design for this same
account: once TODAY's spend crosses SPEND_THRESHOLD_USD while TODAY's ROAS
is still below ROAS_FLOOR, pause the whole campaign.

This is NOT a replacement for campaign_safeguard.py's existing Layer 1
(ROAS-vs-spend throttle, $20/$40 min spend, 0.5 ROAS floor) -- that one
already runs every 30 min and would normally catch a genuine same-day
crash well before $200 of spend. This script is a second, more patient
backstop with a higher ROAS bar (1.0, i.e. "not profitable" rather than
"badly underwater") that only trips once real money (not just $20-40) is
on the line -- it exists to catch a campaign sitting at, say, 0.6-0.9 ROAS
with real spend, which Layer 1's lower 0.5 floor would let keep running.

Pauses at the CAMPAIGN level (update_campaign_status), matching the user's
own words ("pause the campaign") and staying correct regardless of which
ad set currently holds the account's budget.

State (rf_spend_guard_state.json) tracks whether this script is the one
that paused the campaign, and for what date -- so it never touches a
campaign paused manually for some other reason, and it resumes
automatically at the start of the next day (a fresh day resets spend to
zero, so there's no reason to keep yesterday's pause in effect).

Dry-run by default; --execute makes the real pause/resume call.
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from src import config, newsbreak_api as nb  # noqa: E402

STATE_PATH = PROJECT_ROOT / "rf_spend_guard_state.json"
LOG_DIR = PROJECT_ROOT / "logs" / "rf-spend-guard"

SPEND_THRESHOLD_USD = 200.0
ROAS_FLOOR = 1.0


def utc_today_str() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def load_state() -> dict:
    if STATE_PATH.is_file():
        return json.loads(STATE_PATH.read_text())
    return {"paused_by_guard": False, "paused_date": None}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")


def log_line(line: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{utc_today_str()}.md"
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    with path.open("a") as f:
        f.write(f"- {ts} -- {line}\n")


def today_spend_and_roas(ad_account_id: str):
    r = nb.get_report(
        ad_account_id,
        dimensions=["AD_ACCOUNT"],
        metrics=["COST", "CONVERSION", "VALUE"],
        date_range="TODAY",
    )
    rows = r.get("rows", [])
    if not rows:
        return 0.0, 0.0, None
    row = rows[0]
    spend = row["costDecimal"] / 100
    revenue = row["conversionValueDecimal"] / 100
    roas = (revenue / spend) if spend else None
    return spend, revenue, roas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Make real writes (default: dry-run)")
    args = parser.parse_args()

    account = config.get_account("RF")
    ad_account_id = account["ad_account_id"]
    campaign_id = account["campaign_id"]

    spend, revenue, roas = today_spend_and_roas(ad_account_id)
    state = load_state()
    today = utc_today_str()

    roas_display = f"{roas:.2f}" if roas is not None else "n/a"
    print(f"AG | RF today: spend=${spend:.2f} revenue=${revenue:.2f} roas={roas_display}")

    # New day -- if this guard paused the campaign yesterday (or earlier),
    # resume it now so the fresh day's spend starts from zero.
    if state.get("paused_by_guard") and state.get("paused_date") != today:
        print(f"New day ({today}) -- resuming campaign {campaign_id} from guard's own pause.")
        if args.execute:
            nb.update_campaign_status(campaign_id, "ON")
        log_line(f"RESUMED (new day) -- campaign {campaign_id}" + (" [dry-run]" if not args.execute else ""))
        state["paused_by_guard"] = False
        state["paused_date"] = None
        save_state(state)

    should_pause = (
        spend >= SPEND_THRESHOLD_USD
        and roas is not None
        and roas < ROAS_FLOOR
    )

    if should_pause and not state.get("paused_by_guard"):
        print(
            f"TRIP: spend ${spend:.2f} >= ${SPEND_THRESHOLD_USD:.2f} and "
            f"roas {roas_display} < {ROAS_FLOOR:.2f} -- pausing campaign {campaign_id}"
        )
        if args.execute:
            nb.update_campaign_status(campaign_id, "OFF")
        log_line(
            f"PAUSED -- spend=${spend:.2f} revenue=${revenue:.2f} roas={roas_display} "
            f"(threshold ${SPEND_THRESHOLD_USD:.2f}/{ROAS_FLOOR:.2f}) -- campaign {campaign_id}"
            + (" [dry-run]" if not args.execute else "")
        )
        state["paused_by_guard"] = True
        state["paused_date"] = today
        save_state(state)
    elif should_pause and state.get("paused_by_guard"):
        print("Already paused by this guard today -- nothing to do.")
    else:
        print("Healthy -- no action.")


if __name__ == "__main__":
    main()
