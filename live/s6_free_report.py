"""Can Strategy 6 detect and prepare a profitable transaction fast enough using FREE public BSC pending-TX feeds?

    python -m live.s6_free_report          # all data
    python -m live.s6_free_report 24       # last 24 hours

Measured, not assumed. Sources: the multi-feed collector (live/feeds.py) and the production S6 path records
(live_trades rows whose trigger came from the free public mempool), including the timing from pending-TX arrival to a
ready (signed) paper transaction, the same S6 calculation repeated at that moment on the latest pool state, what
happened on chain afterwards (observe()), and the fork execution of the exact transaction.
"""
import json
import re
import statistics
import sys
import time

from common import db
from live import mempool_report
from config import TRADING

TRADING_RUN_SINCE = TRADING["run_since"]


def pct(a, b):
    return f"{a / b:.1%}" if b else "-"


def q(vals, p):
    v = sorted(x for x in vals if x is not None)
    return v[min(len(v) - 1, int(p * len(v)))] if v else None


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else None
    since = time.time() - hours * 3600 if hours else TRADING_RUN_SINCE        # default: the current run only
    mempool_report.main()
    c = db()
    print("\n" + "=" * 100 + "\nS6 ON FREE PENDING TRANSACTIONS (PAPER)\n" + "=" * 100)
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM live_trades WHERE plan_json LIKE '%\"trigger_source\": \"public\"%' AND ts>=?", (since,))] \
        if c.execute("SELECT name FROM sqlite_master WHERE name='live_trades'").fetchone() else []
    span = c.execute("SELECT MIN(ts - window_s), MAX(ts) FROM mempool_feed_window WHERE ts>=?", (since,)).fetchone() \
        if c.execute("SELECT name FROM sqlite_master WHERE name='mempool_feed_window'").fetchone() else (None, None)
    hrs = (span[1] - span[0]) / 3600 if span and span[0] else 0
    if not rows:
        print(f"S6 opportunities from free pending transactions: 0 in {hrs:.1f} h measured")
        print("\nVERDICT: NOT PROVEN - no opportunity was found, so nothing could be prepared or captured.")
        return
    P = [json.loads(r["plan_json"]) for r in rows]
    n = len(rows)
    print(f"measured period: {hrs:.1f} h; S6 opportunities (profitable after gas per S6): {n} "
          f"= {n / max(hrs, 1e-9) * 24:.1f} per day")
    wt = sum(r["would_trade"] for r in rows)
    print(f"pass every production risk check (size, net after bid >= minimum, age, ...): {wt} ({pct(wt, n)})")

    print("\nLatency (ms):        p50      p90")
    for k, label in (("ms_arrival_to_detect", "arrival -> S6 detection"), ("ms_detect_to_ready", "detection -> ready"),
                     ("ms_arrival_to_ready", "arrival -> paper tx ready")):
        v = [p.get(k) for p in P]
        print(f"   {label:<28}{q(v, 0.5) or 0:>8.0f}{q(v, 0.9) or 0:>9.0f}")

    checked = [p for p in P if p.get("still_open_at_ready") is not None]
    still = [p for p in checked if p["still_open_at_ready"]]
    mined = sum(1 for p in checked if p.get("trigger_mined_at_ready"))
    print(f"\nStill open when the paper transaction was ready: {len(still)}/{len(checked)} ({pct(len(still), len(checked))})"
          f"; trigger already mined by then: {mined}")

    outc = {}
    for r in rows:
        outc[r.get("outcome") or "not yet known"] = outc.get(r.get("outcome") or "not yet known", 0) + 1
    print("What happened on chain (after the deadline):")
    for k, v in sorted(outc.items(), key=lambda kv: -kv[1]):
        print(f"   {v:>5}  {k}")
    taken = [int(m.group(1)) for r in rows if (m := re.search(r"taken (\d+) tx later", r.get("outcome_detail") or ""))]
    life = [int(m.group(1)) - (p.get("target_block") or 0) + 1 for r, p in zip(rows, P)
            if (m := re.search(r"block (\d+)", r.get("outcome_detail") or ""))]
    if taken:
        print(f"Opportunity lifetime when another bot took it: median {statistics.median(taken)} tx after the trigger "
              f"(p90 {q(taken, 0.9)})")
    if life:
        print(f"Trigger mined vs target block: median {statistics.median(life)} block(s)")

    # The REAL test: our exact signed transaction replayed right behind the trigger in the block where the trigger
    # actually landed (land_status). EXPIRED = the trigger landed after our bundle's last valid block.
    land = {}
    for r in rows:
        land[r.get("land_status") or "not yet checked"] = land.get(r.get("land_status") or "not yet checked", 0) + 1
    print(f"\nAt the block where the trigger REALLY landed (our exact tx replayed behind it): {land}")
    ok_land = [r for r in rows if r.get("land_status") == "SUCCEEDED"]
    upper = len(ok_land)
    lower = sum(1 for r in ok_land if r.get("outcome") != "taken by another bot")
    print(f"Estimated capture rate: between {pct(lower, n)} (would have succeeded AND no other bot took the gap) and "
          f"{pct(upper, n)} (would have succeeded - if we won the race for that position)")

    theo = sum(r["gross_usd"] - r["gas_usd"] for r in rows)
    theo_bid = sum(r["net_after_bid_usd"] for r in rows)
    paper = sum(r.get("land_net_usd") or 0 for r in ok_land)
    paper_untaken = sum(r.get("land_net_usd") or 0 for r in ok_land if r.get("outcome") != "taken by another bot")
    print(f"Theoretical profit (all opportunities, S6 net of gas): ${theo:,.2f}; after the builder bid: ${theo_bid:,.2f}")
    print(f"Paper profit (exact tx succeeded at the real landing block, after gas and bid): ${paper:,.2f} from "
          f"{upper} trades; of which with no competing bot: ${paper_untaken:,.2f} from {lower}")
    sim_counts = {}
    for r in rows:
        sim_counts[r.get("sim_status") or "not run"] = sim_counts.get(r.get("sim_status") or "not run", 0) + 1
    print(f"Fork execution at detection time: {sim_counts}")
    paper = paper_untaken

    proven = hrs >= 24 and lower > 0 and paper > 0
    print("\nVERDICT: " + ("PROVEN on this data - profitable transactions were prepared while still open and nobody "
                         "else took them" if proven else
                         "NOT PROVEN - " + ("less than 24 h measured; " if hrs < 24 else "")
                         + ("no opportunity was still open at paper-ready and untaken; " if lower == 0 else "")
                         + ("no positive paper profit" if paper <= 0 else "")).rstrip("; "))


if __name__ == "__main__":
    main()
