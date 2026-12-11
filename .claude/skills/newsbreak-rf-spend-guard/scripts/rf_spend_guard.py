#!/usr/bin/env python
"""Runs on a schedule (see .github/workflows/rf-spend-guard.yml), every 30
min, against AG's own "AG | RF" NewsBreak account only. Re-tuned
2026-12-11 (user-specified) to the same ratio-based formula
meta-campaign-safeguard's own Layer 1 uses: once TODAY's spend has
crossed BUDGET_THRESHOLD_PCT (20%) of the account's own currently-active
daily ad set budget, pause the whole campaign if

    spend_today / active_daily_budget > roas_today

rather than comparing ROAS against a flat floor. This is a deliberately
SELF-TIGHTENING bar, not a fixed one: right at the 20% gate the required
ROAS to survive is only >0.20 (very lenient -- little is at risk yet,
and early-day ROAS is often artificially low from attribution lag alone);
by the time 90% of the budget is spent the bar is effectively ~0.9 ROAS
(much closer to breakeven, because a lot more is now at risk); at 100%
spend it's exactly the 1.0 breakeven line. Ported from meta-campaign-
safeguard's own Layer 1 design (25%-of-budget gate there) specifically
because it sidesteps the attribution-lag false-positive problem
structurally, instead of needing a bolted-on special case the way
newsbreak-campaign-safeguard's own (now-disabled) Layer 1 needed
(ROAS_THROTTLE_ZERO_PURCHASE_MULTIPLIER, doubling its spend gate whenever
today showed zero purchases) -- see that script's own docstring for the
case this script no longer needs to special-case.

The budget percentage itself (not a fixed dollar figure) is computed live
each run -- TCPA 27's budget was just dropped from $8,100/day to
$1,500/day the same day this was built, and a fixed dollar threshold
would otherwise go stale again exactly like the account-ID/cron-timing
staleness bugs already hit elsewhere in this project.

Originally designed as a second, more patient backstop alongside
campaign_safeguard.py's own Layer 1 (ROAS-vs-spend throttle, $20/$40 min
spend, 0.5 ROAS floor, every 30 min) -- a flat, higher ROAS bar (1.0) that
only tripped once real money was on the line. campaign_safeguard.py's own
schedule was disabled 2026-12-11 at the user's request
(ad-hogging-safeguard.yml and campaign-safeguard.yml both lost their
schedule triggers that day, manual workflow_dispatch only) -- this script
is now the ONLY automated guard on this account, which is why both its
cadence (every 2 hours -> every 30 min) and its formula (flat 1.0 floor
-> self-tightening ratio) were tightened/upgraded the same day.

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
    gate_threshold = active_budget * BUDGET_THRESHOLD_PCT
    spend_fraction = (spend / active_budget) if active_budget else None
    state = load_state()
    today = utc_today_str()

    roas_display = f"{roas:.2f}" if roas is not None else "n/a"
    spend_fraction_display = f"{spend_fraction:.2f}" if spend_fraction is not None else "n/a"
    print(
        f"AG | RF today: spend=${spend:.2f} revenue=${revenue:.2f} roas={roas_display} "
        f"(active daily budget=${active_budget:.2f}, gate=${gate_threshold:.2f} "
        f"[{BUDGET_THRESHOLD_PCT:.0%} of budget], spend_fraction={spend_fraction_display})"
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
        spend >= gate_threshold
        and roas is not None
        and spend_fraction is not None
        and spend_fraction > roas
    )

    if should_pause and not state.get("paused_by_guard"):
        print(
            f"TRIP: spend ${spend:.2f} >= gate ${gate_threshold:.2f} and "
            f"spend_fraction {spend_fraction_display} > roas {roas_display} -- "
            f"pausing campaign {campaign_id}"
        )
        if args.execute:
            nb.update_campaign_status(campaign_id, "OFF")
        log_line(
            f"PAUSED -- spend=${spend:.2f} revenue=${revenue:.2f} roas={roas_display} "
            f"spend_fraction={spend_fraction_display} (gate ${gate_threshold:.2f}) -- "
            f"campaign {campaign_id}"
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
