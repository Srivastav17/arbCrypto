"""One-time recalculation of historical Strategy 2 trades under the inventory constraint (paper only).

The old code chose the trade size without looking at inventory, so e.g. a $2,000 MAGIC trade was booked against
$500 of inventory. This script:
  1. archives the old numbers (cross_opps_preinv, cross_rebalances_preinv, state keys *_preinv) - nothing is lost,
  2. replays every clean confirmed trade in time order through s2_inventory.Ledger,
  3. caps / rejects each trade by what the ledger could actually fund, books rebalances (with transit time),
  4. writes the corrected size / profit (old values kept in requested_size_usd / requested_net_usd).

Order books were not stored, so a capped trade keeps the SAME net % as the original (flat-book assumption -
INFERRED: a smaller trade usually has slightly better fills, so this is conservative). Coin prices come from
Binance 1-minute candles at the trade time; withdrawal fees are today's values.
Stop the bot before running:  sudo systemctl stop arb-bot && .venv/bin/python recalc_s2.py && sudo systemctl start arb-bot
"""
import json
import sys

import requests

from common import db, get_json, get_state, init_db, set_state
from config import CROSS as CFG
from s2_cross import FEE, Inventory, WithdrawFees
from s2_inventory import Ledger, choose_size

DEEP = 1e18


def kline_price(s, sym, ts):
    try:
        k = get_json(s, "https://api.binance.com/api/v3/klines",
                     {"symbol": sym, "interval": "1m", "startTime": int(ts * 1000) - 60_000, "limit": 2})
        return float(k[-1][4]) if k else None
    except Exception:
        return None


def main():
    init_db()
    c = db()
    if c.execute("SELECT name FROM sqlite_master WHERE name='cross_opps_preinv'").fetchone():
        sys.exit("cross_opps_preinv already exists - the recalculation has already run (refusing to run twice).")

    # ---------------- 1. archive ----------------
    old_summary = json.loads(get_state(c, "cross_inventory_summary") or "{}")
    start_px = json.loads(get_state(c, "cross_inventory_start") or "{}")
    c.execute("CREATE TABLE cross_opps_preinv AS SELECT * FROM cross_opps")
    c.execute("CREATE TABLE cross_rebalances_preinv AS SELECT * FROM cross_rebalances")
    for k in ("cross_inventory", "cross_inventory_start", "cross_inventory_summary"):
        set_state(c, k + "_preinv", get_state(c, k) or "")
    c.commit()

    # ---------------- 2. replay ----------------
    s, fees = requests.Session(), WithdrawFees()
    fees.refresh()
    led = Ledger()
    c.execute("UPDATE cross_opps SET requested_size_usd=size_usd, requested_net_usd=net_profit_usd, cap_reason='' "
              "WHERE requested_size_usd IS NULL")
    c.execute("DELETE FROM cross_rebalances")
    rows = c.execute("SELECT * FROM cross_opps WHERE confirmed=1 AND flag='' ORDER BY ts").fetchall()
    capped = rejected = 0
    old_profit = new_profit = 0.0
    lines = []
    for r in rows:
        sym, t = r["symbol"], r["ts"]
        px = kline_price(s, sym, t) or start_px.get(sym)
        if not px:
            print(f"  ! no price for {sym} - left unchanged")
            continue
        led.ensure(sym, px)
        led.settle(t)
        # flat book at this price reproducing the original net % (fees included)
        k = (1 + r["net_pct"]) / ((1 - FEE[r["buy_ex"]]) * (1 - FEE[r["sell_ex"]]))
        asks, bids = [(px, DEEP)], [(px * k, DEEP)]
        usdt, coin = led.available(sym, r["buy_ex"], r["sell_ex"])
        req, ex, reason = choose_size(asks, bids, FEE[r["buy_ex"]], FEE[r["sell_ex"]], usdt, coin,
                                      sizes=[r["size_usd"]])
        old_profit += r["net_profit_usd"]
        if ex is None or ex["net"] <= 0:
            rejected += 1
            c.execute("UPDATE cross_opps SET confirmed=0, cap_reason=? WHERE id=?",
                      ("historical: " + (reason or "rejected: not profitable"), r["id"]))
            lines.append(f"  REJECTED {sym:<11} requested ${r['size_usd']:>6,.0f} (${r['net_profit_usd']:.3f})  "
                         f"available buy USDT ${usdt:,.2f} / sell coin ${coin * px:,.2f}")
            continue
        if reason:
            capped += 1
        delta = led.apply_trade(sym, r["buy_ex"], r["sell_ex"], ex)
        new_profit += ex["net"]
        c.execute("UPDATE cross_opps SET size_usd=?, net_profit_usd=?, cap_reason=?, inv_delta=? WHERE id=?",
                  (ex["size"], ex["net"], ("historical: " + reason) if reason else "", json.dumps(delta), r["id"]))
        tag = "CAPPED  " if reason else "ok      "
        lines.append(f"  {tag} {sym:<11} requested ${r['size_usd']:>6,.0f} (${r['net_profit_usd']:7.3f}) -> "
                     f"executed ${ex['size']:>8,.2f} (${ex['net']:7.3f})")
        if led.needs_rebalance(sym, px):
            rb = led.rebalance(sym, px, fees, t)
            if rb:
                c.execute("INSERT INTO cross_rebalances (ts, symbol, moved_usd, cost_usd, detail) VALUES (?,?,?,?,?)",
                          (t, sym, rb[1], rb[0], "recalc: " + rb[2]))
                lines.append(f"           rebalance {sym}: moved ${rb[1]:,.0f}, fees ${rb[0]:.3f}")
    set_state(c, "cross_ledger", led.dumps())
    c.commit()

    # ---------------- 3. corrected summary at current prices ----------------
    prices = {}
    for sym in led.s:
        try:
            prices[sym] = float(get_json(s, "https://api.binance.com/api/v3/ticker/price", {"symbol": sym})["price"])
        except Exception:
            pass
    new = Inventory(c, fees)
    new.led = led
    summ = new.summarize(prices)
    c.commit()

    tot = lambda d, k: sum(v.get(k, 0) for v in d.values())
    print("\n".join(lines))
    print(f"\nclean trades replayed: {len(rows)}   capped: {capped}   rejected: {rejected}")
    print(f"{'':28}{'OLD':>12}{'CORRECTED':>12}")
    print(f"{'Gross trade profit':28}{old_profit:>12.3f}{new_profit:>12.3f}")
    print(f"{'Rebalancing paid':28}{tot(old_summary, 'rebal_paid'):>12.3f}{tot(summ, 'rebal_paid'):>12.3f}")
    print(f"{'Rebalancing pending':28}{tot(old_summary, 'rebal_pending'):>12.3f}{tot(summ, 'rebal_pending'):>12.3f}")
    print(f"{'Net (trades - rebalancing)':28}{tot(old_summary, 'net'):>12.3f}{tot(summ, 'net'):>12.3f}")
    print(f"{'Inventory price P&L':28}{tot(old_summary, 'price_pnl'):>12.3f}{tot(summ, 'price_pnl'):>12.3f}")
    print(f"{'Net portfolio P&L':28}{'n/a':>12}{tot(summ, 'portfolio_pnl'):>12.3f}")
    m = c.execute("SELECT * FROM cross_opps WHERE symbol='MAGICUSDT' AND requested_size_usd>=2000").fetchall()
    for r in m:
        print(f"\nMAGIC id {r['id']}: requested ${r['requested_size_usd']:,.0f} / ${r['requested_net_usd']:.2f} -> "
              f"counted ${r['size_usd']:,.2f} / ${r['net_profit_usd']:.2f} (confirmed={r['confirmed']}) "
              f"[{r['cap_reason']}]")


if __name__ == "__main__":
    main()
