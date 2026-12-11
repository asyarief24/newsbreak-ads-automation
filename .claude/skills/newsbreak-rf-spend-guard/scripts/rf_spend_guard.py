#!/usr/bin/env python
"""Runs on a schedule (see .github/workflows/rf-spend-guard.yml), every 2
hours, against AG's own "AG | RF" NewsBreak account only. User-specified
rule (2026-12-10), deliberately simple and distinct from
newsbreak-campaign-safeguard's own tuned 4-layer design for this same
account: once TODAY's spend crosses BUDGET_THRESHOLD_PCT (20%) of the
account's own currently-active daily ad set budget while TODAY's ROAS is
still below ROAS_FLOOR, pause the whole campaign.

Re-tuned 2026-12-11 (user-specified) from a flat $200 to a proportional
20%-of-budget trip-wire, computed live each run rather than hardcoded --
TCPA 27's budget was just dropped from $8,100/day to $1,500/day the same
day, and a fixed dollar threshold would otherwise go stale again exactly
like the account-ID/cron-timing staleness bugs already hit elsewhere in
this project. At $1,500/day this lands at $300 -- a deliberately higher
bar than the old $200, since more spend should be let through before
judging a single day's ROAS, given how much day-to-day ROAS has swung in
this account's own real history (0.43 to 2.19 over the trailing 30 days).

Originally designed as a second, more patient backstop alongside
campaign_safeguard.py's own Layer 1 (ROAS-vs-spend throttle, $20/$40 min
spend, 0.5 ROAS floor, every 30 min) -- a higher ROAS bar (1.0, i.e. "not
profitable" rather than "badly underwater") that only trips once real
money is on the line, catching a campaign sitting at, say, 0.6-0.9 ROAS
that Layer 1's lower 0.5 floor would let keep running.

campaign_safeguard.py's own schedule was disabled 2026-12-11 at the
user's request (ad-hogging-safeguard.yml and campaign-safeguard.yml both
lost their schedule triggers that day, manual workflow_dispatch only) --
this script is now the ONLY automated guard on this account, which is why
its own cadence was tightened from every 2 hours to every 30 min the same
day (see rf-spend-guard.yml's own comment).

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

BUDGET_THRESHOLD_PCT = 0.20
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


def active_daily_budget_usd(ad_account_id: str, campaign_id: str) -> float:
    """Sums the DAILY budget (in USD) of every currently-ON ad set in this
    campaign -- read live each run so the threshold below tracks a real
    budget change (like today's $8,100 -> $1,500 drop) automatically,
    instead of needing a code edit every time the budget moves."""
    ad_sets = nb.get_ad_sets(ad_account_id, campaign_ids=[campaign_id], page_size=200)
    total_cents = sum(
        a["budget"] for a in ad_sets.get("list", [])
        if a.get("status") == "ON" and a.get("budgetType") == "DAILY"
    )
    return total_cents / 100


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
    active_budget = active_daily_budget_usd(ad_account_id, campaign_id)
    spend_threshold = active_budget * BUDGET_THRESHOLD_PCT
    state = load_state()
    today = utc_today_str()

    roas_display = f"{roas:.2f}" if roas is not None else "n/a"
    print(
        f"AG | RF today: spend=${spend:.2f} revenue=${revenue:.2f} roas={roas_display} "
        f"(active daily budget=${active_budget:.2f}, trip-wire=${spend_threshold:.2f} "
        f"[{BUDGET_THRESHOLD_PCT:.0%} of budget])"
    )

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
        spend >= spend_threshold
        and roas is not None
        and roas < ROAS_FLOOR
    )

    if should_pause and not state.get("paused_by_guard"):
        print(
            f"TRIP: spend ${spend:.2f} >= ${spend_threshold:.2f} and "
            f"roas {roas_display} < {ROAS_FLOOR:.2f} -- pausing campaign {campaign_id}"
        )
        if args.execute:
            nb.update_campaign_status(campaign_id, "OFF")
        log_line(
            f"PAUSED -- spend=${spend:.2f} revenue=${revenue:.2f} roas={roas_display} "
            f"(threshold ${spend_threshold:.2f}/{ROAS_FLOOR:.2f}) -- campaign {campaign_id}"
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
