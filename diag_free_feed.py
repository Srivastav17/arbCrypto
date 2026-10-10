"""Live check of the FREE pending-trade path on the real BSC market (read-only; nothing is sent).

Runs the production pieces for N minutes: PoolTracker (free WebSocket) + PublicMempool (free public mempool) +
Backrunner, and reports: pending swaps seen/decoded/touching our pools, raw-transaction rebuild rate, opportunities,
and the ACCURACY of the pending-swap predictions against the pools' real mined state.
Usage: python diag_free_feed.py [minutes=6]
"""
import os
import statistics
import sys
import threading
import time

os.environ["ARB_LOG"] = "diag"

from config import TRADING  # noqa: E402
from live import stream  # noqa: E402
from live.pending import PublicMempool  # noqa: E402


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 6
    print("discovering pools + live state (free nodes, read-only)...", flush=True)
    tracker = stream.PoolTracker(TRADING["bsc_wss"])
    threading.Thread(target=tracker.run, daemon=True).start()
    while tracker.states is None:
        time.sleep(0.5)
    opps = []
    br = stream.Backrunner(tracker, opps.append, "")
    pm = PublicMempool(tracker, br, TRADING["mempool_wss"])
    pm.accuracy_rows = []
    threading.Thread(target=pm.feed, daemon=True).start()
    print(f"running {minutes:g} min on the live market...", flush=True)
    end = time.time() + minutes * 60
    while time.time() < end:
        time.sleep(30)
        s = pm.stats
        print(f"  {s['pending']} pending, {s['router']} router swaps, {s['decoded']} decoded, {s['touching']} touch our "
              f"pools, {s['raw_ok']} raw rebuilt, {len(opps)} opportunities, {len(pm.accuracy_rows)} accuracy checks",
              flush=True)
    time.sleep(10)                                     # let the last predicted swaps get mined
    rows = pm.accuracy_rows
    errs = [r[6] for r in rows if r[6] is not None]
    print(f"\n=== {minutes:g} min on the live market (free sources only) ===")
    s = pm.stats
    print(f"pending txs {s['pending']}, router swaps {s['router']}, decoded {s['decoded']}, touching our pools "
          f"{s['touching']}, signed tx rebuilt {s['raw_ok']}/{s['touching']}")
    if errs:
        by = {}
        for r in rows:
            if r[6] is not None:
                by.setdefault(r[3], []).append(r[6])
        print(f"prediction vs real mined pool state: {len(errs)} checks, median error {statistics.median(errs):.2e}, "
              f"within 0.01%: {sum(e < 1e-4 for e in errs)}/{len(errs)}, within 1%: {sum(e < 1e-2 for e in errs)}/{len(errs)}")
        for dex, v in sorted(by.items()):
            print(f"   {dex:<22} {len(v):>4} checks, median error {statistics.median(v):.2e}")
    else:
        print("no prediction could be checked against a mined swap yet")
    print(f"opportunities from pending swaps: {len(opps)}")
    for o in sorted(opps, key=lambda o: -o["gap"]["net_usd"])[:8]:
        g = o["gap"]
        print(f"   {g['route']:<52} size ${g['input_usd']:>9,.0f}  net ${g['net_usd']:.4f}  "
              f"trigger {o['trigger']['hash'][:12]}...  raw {'yes' if o['trigger']['txs'][0].get('raw') else 'NO'}")


if __name__ == "__main__":
    main()
