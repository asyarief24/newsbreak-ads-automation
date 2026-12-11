#!/usr/bin/env python
"""Read-only diagnostic for AG | RF's TCPA 27 ad set -- NOT a safeguard,
makes zero writes ever (no --execute flag exists). Reports two separate
things and recommends next actions; a human (or Claude) still decides
whether to act, same as meta-analyze-recommend's own role on the Meta
side.

1. FATIGUE WATCH (core winners only) -- compares each core winner's
   trailing 3-day CTR/CPM against its own prior 3-day window. Flags
   fatigue if CTR is down AND CPM is up by >= FATIGUE_PCT (10%, matching
   meta-ad-hogging-safeguard's own fatigue threshold on the Meta side) --
   catches a winner wearing out before ROAS actually confirms it.

2. CHALLENGER ROTATION (everything else currently active) -- for each
   non-core-winner ad, reports lifetime-since-launch spend/conversions/
   ROAS and classifies it as one of:
     - STARVED: active >= STARVATION_DAYS days with < STARVATION_MIN_IMPR
       impressions -- not getting a fair test at all, candidate to pause
       and free the slot for something else.
     - EARLY_KILL: spend >= EARLY_KILL_SPEND_USD with zero conversions --
       real negative signal, don't need to wait for full burn-in.
     - BURN_IN_REACHED: spend >= BURNIN_SPEND_USD -- enough signal to
       judge; reports ROAS so a promote/hold/cut call can be made.
     - WATCHING: still under every threshold above -- too early to judge,
       leave it running.

   Also prints the top-ranked candidates from rotation_bench.json (paused
   ads worth reconsidering, see that file's own comments) so a freed
   slot has an immediate next pick instead of needing fresh creative
   built from scratch every time.

CORE_WINNER_AD_IDS, the ad set ID, and every threshold below are hardcoded
for this one account/ad set -- deliberately simple, matching
rf_spend_guard.py's own convention, rather than building a generic
multi-account framework this project doesn't need yet.

No notification of any kind -- prints to console and appends to
logs/fatigue-rotation/<UTC date>.md, same "only log when there's
something to say" convention as the other safeguards in this project
(though this one logs every run's full report, since -- unlike a
pause/resume safeguard -- there's no "healthy, nothing happened" case
that's safe to skip: the challenger classifications are the whole point
of running this at all).
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from src import config, newsbreak_api as nb  # noqa: E402

AD_SET_ID = "2094952544982056961"  # TCPA 27 - Newsbreak

CORE_WINNER_AD_IDS = {
    "2122468730748596226": "IMG 2 V 8",
    "2122460979371442178": "IMG 2 V 2",
    "2122472677553733634": "IMG 2 V 13",
}

FATIGUE_PCT = 0.10          # CTR down AND CPM up by at least this much -> flag
FATIGUE_WINDOW_DAYS = 3     # trailing N days vs prior N days

STARVATION_DAYS = 3
STARVATION_MIN_IMPR = 10

EARLY_KILL_SPEND_USD = 25.0
BURNIN_SPEND_USD = 40.0

BENCH_PATH = Path(__file__).resolve().parent.parent / "rotation_bench.json"
LOG_DIR = PROJECT_ROOT / "logs" / "fatigue-rotation"


def utc_today() -> datetime:
    return datetime.now(timezone.utc)


def date_str(d: datetime) -> str:
    return d.date().isoformat()


def log_line(line: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{date_str(utc_today())}.md"
    with path.open("a") as f:
        f.write(line + "\n")


def fixed_window_report(ad_account_id: str, ad_id: str, start: datetime, end: datetime):
    """CTR/CPM/COST for one ad over one fixed date window."""
    r = nb.get_report(
        ad_account_id,
        dimensions=["AD"],
        metrics=["COST", "IMPRESSION", "CLICK", "CTR", "CPM"],
        date_range="FIXED",
        start_date=date_str(start),
        end_date=date_str(end),
        filter_type="AD",
        filter_ids=[ad_id],
    )
    rows = r.get("rows", [])
    if not rows:
        return None
    row = rows[0]
    return {
        "spend": row["costDecimal"] / 100,
        "impressions": row.get("impression", 0),
        "clicks": row.get("click", 0),
        "ctr": row.get("ctrDecimal", 0) / 100 if "ctrDecimal" in row else row.get("ctr"),
        "cpm": row.get("cpmDecimal", 0) / 100 if "cpmDecimal" in row else row.get("cpm"),
    }


def check_fatigue(ad_account_id: str, ad_id: str, name: str) -> dict:
    today = utc_today()
    recent_end = today - timedelta(days=1)
    recent_start = recent_end - timedelta(days=FATIGUE_WINDOW_DAYS - 1)
    prior_end = recent_start - timedelta(days=1)
    prior_start = prior_end - timedelta(days=FATIGUE_WINDOW_DAYS - 1)

    recent = fixed_window_report(ad_account_id, ad_id, recent_start, recent_end)
    prior = fixed_window_report(ad_account_id, ad_id, prior_start, prior_end)

    result = {"name": name, "ad_id": ad_id, "recent": recent, "prior": prior, "fatigued": False}

    if not recent or not prior or not recent.get("ctr") or not prior.get("ctr"):
        result["note"] = "insufficient data in one or both windows"
        return result

    ctr_change = (recent["ctr"] - prior["ctr"]) / prior["ctr"]
    cpm_change = (recent["cpm"] - prior["cpm"]) / prior["cpm"] if prior.get("cpm") else 0

    result["ctr_change_pct"] = ctr_change
    result["cpm_change_pct"] = cpm_change
    result["fatigued"] = ctr_change <= -FATIGUE_PCT and cpm_change >= FATIGUE_PCT
    return result


def lifetime_since_launch(ad_account_id: str, ad_id: str, created_ts: int) -> dict:
    created = datetime.fromtimestamp(created_ts, tz=timezone.utc)
    start = created
    end = utc_today()
    r = nb.get_report(
        ad_account_id,
        dimensions=["AD"],
        metrics=["COST", "IMPRESSION", "CLICK", "CONVERSION", "VALUE"],
        date_range="FIXED",
        start_date=date_str(start),
        end_date=date_str(end),
        filter_type="AD",
        filter_ids=[ad_id],
    )
    rows = r.get("rows", [])
    days_active = max(1, (end.date() - created.date()).days)
    if not rows:
        return {"spend": 0.0, "revenue": 0.0, "conversions": 0, "impressions": 0, "days_active": days_active}
    row = rows[0]
    spend = row["costDecimal"] / 100
    revenue = row["conversionValueDecimal"] / 100
    return {
        "spend": spend,
        "revenue": revenue,
        "conversions": row.get("conversion", 0),
        "impressions": row.get("impression", 0),
        "roas": (revenue / spend) if spend else None,
        "days_active": days_active,
    }


def classify_challenger(perf: dict) -> str:
    if perf["days_active"] >= STARVATION_DAYS and perf["impressions"] < STARVATION_MIN_IMPR:
        return "STARVED"
    if perf["spend"] >= EARLY_KILL_SPEND_USD and perf["conversions"] == 0:
        return "EARLY_KILL"
    if perf["spend"] >= BURNIN_SPEND_USD:
        return "BURN_IN_REACHED"
    return "WATCHING"


def load_bench() -> list:
    if not BENCH_PATH.is_file():
        return []
    return json.loads(BENCH_PATH.read_text()).get("bench", [])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()  # no flags -- read-only, nothing to toggle

    account = config.get_account("RF")
    ad_account_id = account["ad_account_id"]

    ads = nb.get_ads(ad_account_id, ad_set_ids=[AD_SET_ID], page_size=200)
    active_ads = [a for a in ads.get("list", []) if a["status"] == "ON"]

    lines = [f"# Fatigue & rotation check -- {date_str(utc_today())}", ""]

    lines.append("## Fatigue watch (core winners)")
    for ad_id, name in CORE_WINNER_AD_IDS.items():
        res = check_fatigue(ad_account_id, ad_id, name)
        if res.get("note"):
            lines.append(f"- {name}: {res['note']}")
            continue
        flag = "**FATIGUED**" if res["fatigued"] else "healthy"
        lines.append(
            f"- {name}: CTR {res['ctr_change_pct']:+.0%}, CPM {res['cpm_change_pct']:+.0%} "
            f"(trailing {FATIGUE_WINDOW_DAYS}d vs prior {FATIGUE_WINDOW_DAYS}d) -- {flag}"
        )

    lines.append("")
    lines.append("## Challenger rotation (all other currently-active ads)")
    challengers = [a for a in active_ads if a["id"] not in CORE_WINNER_AD_IDS]
    if not challengers:
        lines.append("- none currently active")
    for a in challengers:
        perf = lifetime_since_launch(ad_account_id, a["id"], int(a["createTime"]))
        verdict = classify_challenger(perf)
        roas_display = f"{perf['roas']:.2f}" if perf.get("roas") is not None else "n/a"
        lines.append(
            f"- {a['name']}: spend=${perf['spend']:.2f} conv={perf['conversions']} "
            f"roas={roas_display} impressions={perf['impressions']} "
            f"days_active={perf['days_active']} -- **{verdict}**"
        )

    lines.append("")
    lines.append("## Rotation bench (next candidates if a slot frees up)")
    bench = load_bench()
    if not bench:
        lines.append("- rotation_bench.json not found or empty")
    else:
        for entry in bench[:5]:
            lines.append(
                f"- {entry['name']} (ad_id {entry['ad_id']}): last known roas={entry.get('last_roas', 'n/a')}, "
                f"{entry.get('note', '')}"
            )

    report = "\n".join(lines)
    print(report)
    log_line(report)


if __name__ == "__main__":
    main()
