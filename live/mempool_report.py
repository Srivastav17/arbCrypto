"""Free public-mempool coverage report, from the multi-feed collector's measurements (live/feeds.py).

    python -m live.mempool_report            # everything collected
    python -m live.mempool_report 24         # last 24 hours

Reports only what was measured: per-feed volume, unique transactions, overlap, single-feed-only, latency vs the
earliest feed, coverage of every cumulative feed set (in MEMPOOL_FEEDS order) for all / DEX / decoded / S6-pool
transactions and S6 opportunities, opportunities per day, and what the risk checks did with them.
"""
import collections
import json
import statistics
import sys
import time

from common import db
from config import TRADING

TRADING_RUN_SINCE = TRADING["run_since"]
from live.feeds import parse_feeds


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else None
    since = time.time() - hours * 3600 if hours else TRADING_RUN_SINCE        # default: the current run only
    c = db()
    if not c.execute("SELECT name FROM sqlite_master WHERE name='mempool_mask_window'").fetchone():
        print("no multi-feed measurements yet")
        return
    span = c.execute("SELECT MIN(ts - window_s), MAX(ts) FROM mempool_feed_window WHERE ts>=?", (since,)).fetchone()
    if not span[0]:
        print("no multi-feed measurements in this period")
        return
    hrs = (span[1] - span[0]) / 3600
    order = [n for n, _ in parse_feeds(TRADING["mempool_feeds"])]
    masks = collections.defaultdict(lambda: [0, 0, 0, 0, 0])
    for key, *v in c.execute("SELECT mask, SUM(n_all), SUM(n_router), SUM(n_decoded), SUM(n_touching), SUM(n_opps) "
                             "FROM mempool_mask_window WHERE ts>=? GROUP BY mask", (since,)):
        masks[key] = v
    names = sorted({n for k in masks for n in k.split("+")}, key=lambda n: order.index(n) if n in order else 99)
    print(f"FREE PUBLIC-MEMPOOL COVERAGE - {hrs:.1f} hours measured ({time.strftime('%Y-%m-%d %H:%M')})\n")

    print("1. Per feed")
    print(f"   {'feed':<14}{'pending msgs':>14}{'first seen':>12}{'only here':>11}{'lat p50 ms':>12}{'lat p90 ms':>12}"
          f"{'connected':>11}{'disconnects':>13}")
    for n in names:
        r = c.execute("SELECT SUM(msgs), SUM(firsts), SUM(only_here), SUM(lat_n), SUM(connected_s), SUM(disconnects), "
                      "SUM(window_s) "
                      "FROM mempool_feed_window WHERE feed=? AND ts>=?", (n, since)).fetchone()
        p = c.execute("SELECT lat_p50_ms, lat_p90_ms, lat_n FROM mempool_feed_window WHERE feed=? AND ts>=? "
                      "AND lat_n>0", (n, since)).fetchall()
        w = sum(x[2] for x in p) or 1
        p50 = sum(x[0] * x[2] for x in p) / w if p else None
        p90 = sum(x[1] * x[2] for x in p) / w if p else None
        up = (r[4] or 0) / max(r[6] or 0, 1)          # connected share of the time actually measured
        fmt = lambda v: f"{v:>12.0f}" if v is not None else f"{'-':>12}"
        print(f"   {n:<14}{r[0] or 0:>14,}{r[1] or 0:>12,}{r[2] or 0:>11,}{fmt(p50)}{fmt(p90)}{up:>10.0%}{r[5] or 0:>13}")
    tot = [sum(v[i] for v in masks.values()) for i in range(5)]
    multi = sum(v[0] for k, v in masks.items() if "+" in k)
    print(f"   unique transactions across all feeds: {tot[0]:,}; seen by 2+ feeds: {multi / max(tot[0], 1):.1%}")
    print("   (latency = how much later than the EARLIEST feed this feed reported the same transaction)")

    print("\n2. Coverage of each cumulative feed set (share of everything any feed saw)")
    labels = ["all txs", "DEX router", "decoded", "touch S6 pools", "S6 opportunities"]
    print(f"   {'feeds':<40}" + "".join(f"{x:>17}" for x in labels))
    for i in range(1, len(names) + 1):
        subset = set(names[:i])
        row = [sum(v[j] for k, v in masks.items() if set(k.split("+")) & subset) for j in range(5)]
        print(f"   {' + '.join(names[:i]):<40}" + "".join(
            f"{row[j]:>9,} {row[j] / tot[j]:>6.1%}" if tot[j] else f"{row[j]:>9,} {'-':>6}" for j in range(5)))
    print("   incremental value of each added feed = the step from the row above")

    print("\n3. Opportunities")
    opps = c.execute("SELECT hash, feeds FROM mempool_dex_tx WHERE opps > 0 AND first_ts>=?", (since,)).fetchall()
    one = [o for o in opps if "+" not in o[1]]
    print(f"   S6 opportunities from pending trades: {tot[4]:,} = {tot[4] / max(hrs, 1e-9) * 24:,.1f} per day "
          f"(from {len(opps)} trigger transactions)")
    print(f"   triggers visible on only ONE feed: {len(one)}/{len(opps)}"
          + (f" = {len(one) / len(opps):.0%}" if opps else "")
          + (f"  (by feed: {dict(collections.Counter(o[1] for o in one))})" if one else ""))
    rows = c.execute("SELECT would_trade, reasons, net_after_bid_usd, gross_usd FROM live_trades "
                     "WHERE plan_json LIKE '%\"trigger_source\": \"public\"%' AND ts>=?", (since,)).fetchall() \
        if c.execute("SELECT name FROM sqlite_master WHERE name='live_trades'").fetchone() else []
    if rows:
        ok = [r for r in rows if r[0]]
        print(f"   planned by the production path: {len(rows)}; pass every risk check (would trade): {len(ok)}; "
              f"rejected: {len(rows) - len(ok)}")
        why = collections.Counter(x.split(" (")[0].split(" $")[0].strip() for r in rows if not r[0]
                                  for x in (r[1] or "").split(";") if x.strip() and not x.strip().startswith("PAPER")
                                  and not x.strip().startswith("not sent"))
        for reason, n in why.most_common(6):
            print(f"     {n:>5} x {reason}")
        print(f"   gross of all planned: ${sum(r[3] for r in rows):,.2f}; median net after gas+bid "
              f"${statistics.median(r[2] for r in rows):.4f}")
    lat = collections.defaultdict(list)
    for (lj,) in c.execute("SELECT latency_ms FROM mempool_dex_tx WHERE first_ts>=?", (since,)):
        for n, ms in json.loads(lj).items():
            if ms > 0:
                lat[n].append(ms)
    if lat:
        print("\n4. DEX-transaction latency vs earliest feed (exact, per transaction):")
        for n in names:
            v = sorted(lat.get(n, []))
            if v:
                print(f"   {n:<14} later on {len(v):,} DEX txs: median {statistics.median(v):.0f} ms, "
                      f"p90 {v[int(0.9 * (len(v) - 1))]:.0f} ms")


if __name__ == "__main__":
    main()
