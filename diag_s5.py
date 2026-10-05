"""Diagnostic: break each strategy-5 position's P&L into its parts, using live prices."""
import time

import requests

import s5_delta_funding as s5
from common import db

c = db()
others = s5.Others()
books = {"delta": s5.delta_snapshot(requests.Session()), "binance": others.binance(), "bybit": others.bybit()}

# Delta top-of-book depth in USD (contracts x contract value x price)
depth = {}
for t in requests.get("https://api.india.delta.exchange/v2/tickers",
                      params={"contract_types": "perpetual_futures"}, timeout=20).json()["result"]:
    q = t.get("quotes") or {}
    try:
        cv = float(t.get("contract_value") or 0)
        px = float(t["mark_price"])
        depth[t["underlying_asset_symbol"]] = (float(q.get("bid_size") or 0) * cv * px,
                                               float(q.get("ask_size") or 0) * cv * px)
    except (TypeError, ValueError, KeyError):
        pass

for p in c.execute("SELECT * FROM xfund_positions ORDER BY id").fetchall():
    base = p["base_ex"] or "delta"
    d, o = books[base].get(p["coin"]), books[p["other_ex"]].get(p["coin"])
    if not d or not o:
        print(p["coin"], "no data")
        continue
    sign = 1 if p["delta_side"] == "long" else -1
    dx, ox = s5.leg_prices(p["delta_side"], d, o, closing=True)
    base_leg = sign * p["qty"] * (dx - p["delta_entry"])
    other_leg = -sign * p["qty"] * (ox - p["other_entry"])
    exit_fees = p["qty"] * (dx * s5.fee_rate(base) + ox * s5.fee_rate(p["other_ex"]))
    gap_now = sign * (o["rate_h"] - d["rate_h"]) * 8760
    entry_spread = (p["other_entry"] / p["delta_entry"] - 1) * 100
    mid_spread_now = ((o["bid"] + o["ask"]) / (d["bid"] + d["ask"]) - 1) * 100
    dep = depth.get(p["coin"], (0, 0)) if base == "delta" else ("-", "-")
    print(f"{p['coin']:<6}{p['delta_side']:<6}{base:<8}/{p['other_ex']:<8} {p['status']:<6} "
          f"age {(time.time() - p['opened_at']) / 3600:4.1f}h | hedge {base_leg + other_leg:+.3f} "
          f"(base {base_leg:+.3f}, other {other_leg:+.3f}) | funding {p['funding_usd']:+.3f} | "
          f"fees in -{p['fees_usd']:.3f} out -{exit_fees:.3f} | mtm {p['mtm_pnl_usd']:+.3f} | "
          f"gap entry {p['entry_apr']:.0%} now {gap_now:.0%} | price diff entry {entry_spread:+.2f}% "
          f"now {mid_spread_now:+.2f}% | delta depth bid/ask $ {dep}")
