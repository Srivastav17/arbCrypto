"""Paper-trading report for all four strategies.

    python report.py            # everything recorded so far
    python report.py 24         # last 24 hours only
"""
import json
import statistics
import sys
import time
from collections import Counter

from common import db, get_state, init_db, strategy_days
from s2_cross import cap_counts, rebalance_summary, robustness
from config import FUNDING, USD_INR, XFUND


def inr(usd):
    return f"${usd:,.2f} (Rs {usd * USD_INR:,.0f})"


def split_window(rows, since):
    """Positions opened inside the window, and older positions that are still open."""
    fresh = [r for r in rows if r["opened_at"] >= since]
    carried = [r for r in rows if r["opened_at"] < since]
    if carried:
        pnl = sum(r["mtm_pnl_usd"] or 0 for r in carried)
        print(f"  {len(carried)} position(s) opened before this window are still open "
              f"(lifetime P&L {inr(pnl)}) - listed but not counted in the window totals.")
    return fresh, carried


def monthly(total_usd, days):
    """Extrapolate to a month only once there is at least a day of data."""
    if days < 1:
        return f"(monthly estimate after 1 day of data; {days * 24:.1f}h so far)"
    return f"~ {inr(total_usd / days * 30)} per month"


def section(title):
    print("\n" + "=" * 70 + f"\n{title}\n" + "=" * 70)


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else None
    since = time.time() - hours * 3600 if hours else 0
    init_db()
    c = db()
    print(f"PAPER TRADING REPORT - {time.strftime('%Y-%m-%d %H:%M')}"
          + (f" - last {hours:g}h" if hours else " - all time"))

    section("Bot status")
    for r in c.execute("SELECT * FROM heartbeat ORDER BY strategy"):
        age = time.time() - r["ts"]
        status = "OK" if age < 300 else f"STALE ({age / 60:.0f} min)"
        print(f"  {r['strategy']:<16} {status:<16} {r['note']}")

    # ---------------- 1. Funding ----------------
    section("1. Funding-rate arbitrage (long spot + short perp)")
    capital = FUNDING["capital_usd_per_exchange"] * 2
    rows, carried = split_window(c.execute(
        "SELECT * FROM funding_positions WHERE opened_at>=? OR status='open'", (since,)).fetchall(), since)
    if not rows:
        print("  No new positions in this window." if carried else "  No positions yet (needs a coin with funding >= "
              f"{FUNDING['entry_apr']:.0%} APR that beats fees).")
    else:
        realized = sum(r["pnl_usd"] or 0 for r in rows if r["status"] == "closed")
        unreal = sum(r["mtm_pnl_usd"] or 0 for r in rows if r["status"] == "open")
        funding = sum(r["funding_usd"] for r in rows)
        fees = sum(r["fees_usd"] for r in rows)
        days = strategy_days(c, "s1_funding", since)
        total = realized + unreal
        print(f"  Paper capital: {inr(capital)}   running {days:.1f} days")
        print(f"  Positions: {sum(r['status'] == 'open' for r in rows)} open, "
              f"{sum(r['status'] == 'closed' for r in rows)} closed")
        print(f"  Funding collected: {inr(funding)}   fees paid: {inr(fees)}")
        print(f"  Net P&L (realized + open, after exit costs): {inr(total)}")
        if days >= 1:
            print(f"  -> annualized on capital: {total / capital * 365 / days:.1%}")
        print(f"  -> {monthly(total, days)}")
        worst = max(r["max_up_move"] for r in rows)
        print(f"  Biggest price spike against the short leg: {worst:.1%} "
              f"(1x short is liquidated near +100%)")
        print("  Positions:")
        for r in rows + carried:
            pnl = r["pnl_usd"] if r["status"] == "closed" else r["mtm_pnl_usd"]
            print(f"    {r['exchange']:<8}{r['symbol']:<14}{r['status']:<7} entry APR {r['entry_apr']:>6.1%}  "
                  f"funding ${r['funding_usd']:>7.3f}  P&L ${pnl:>7.3f}  {r['close_reason'] or ''}")

    # ---------------- 2. Cross-exchange ----------------
    section("2. Cross-exchange arbitrage (Binance <-> Bybit spot)")
    rows = c.execute("SELECT * FROM cross_opps WHERE ts>=?", (since,)).fetchall()
    if not rows:
        print("  No gaps bigger than fees seen yet.")
    else:
        conf = [r for r in rows if r["confirmed"]]
        clean = [r for r in conf if not r["flag"]]
        print(f"  Order-book checks of gaps > fees: {len(rows)}")
        print(f"  Still profitable after order-book check + delay: {len(conf)} "
              f"({len(clean)} clean, {len(conf) - len(clean)} suspicious/persistent)")
        if clean:
            paid, pending, price_pnl = rebalance_summary(c, since)   # pending + price P&L are ALL-TIME
            trade_tot = sum(r["net_profit_usd"] for r in clean)
            n_cap, n_rej = cap_counts(c, since)
            print(f"  PAPER (hypothetical) - trades capped by inventory: {n_cap}, rejected: {n_rej}")
            if since:   # only trades and rebalancing paid can be split by time; never mix them with all-time values
                tot = trade_tot - paid
                print(f"  Gross trade profit {inr(trade_tot)} - rebalancing paid {inr(paid)} (this window)")
                print(f"  All-time, not windowed: rebalancing pending {inr(pending)}, "
                      f"inventory price P&L {inr(price_pnl)}")
            else:
                tot = trade_tot - paid - pending
                print(f"  Gross trade profit {inr(trade_tot)} - rebalancing paid {inr(paid)} - pending {inr(pending)}")
                print(f"  Inventory price P&L (unhedged): {inr(price_pnl)}   "
                      f"Net portfolio P&L: {inr(trade_tot - paid + price_pnl)}")
            per_coin = json.loads(get_state(c, "cross_inventory_summary") or "{}")
            for sym, v in sorted(per_coin.items(), key=lambda kv: -kv[1]["trades"]):
                print(f"    {sym:<12} {v['trades']:>3} trades  profit ${v['trade_profit']:>7.3f}  "
                      f"rebalancing ${v['rebal_paid'] + v['rebal_pending']:>6.3f}  net ${v['net']:>7.3f}  "
                      f"stock price change ${v['price_pnl']:>8.2f}")
            print(f"  Net (trades - rebalancing): {inr(tot)}  {monthly(tot, strategy_days(c, "s2_cross", since))}")
            rb = robustness(c, strategy_days(c, "s2_cross", since), since)
            print(f"  Net without the top {rb['top_n']} trades: {inr(rb['net_ex_top'])}   "
                  f"(top {rb['top_n']} made {rb['top_share']:.0%} of trade profit)")
            print(f"  Big gaps (>= {rb['big_gap']:.0%}): {rb['big_gaps']}"
                  + (f" = {rb['big_gaps_per_day']:.1f} per day" if rb["big_gaps_per_day"] is not None else ""))
            print(f"  Capital in inventory: {inr(rb['capital'])} ({rb['coins']} coins x 4 balances)"
                  + (f"   APR on it: {rb['apr']:.1%}" if rb["apr"] is not None else "   APR after 1 day of data"))
            print(f"  Median profit per trade: ${statistics.median(r['net_profit_usd'] for r in clean):.3f}")
            print(f"  Trades by size: {dict(Counter(int(r['size_usd']) for r in clean))}")
            print("  Top coins:", ", ".join(f"{s} ({n})" for s, n in
                                            Counter(r["symbol"] for r in clean).most_common(8)))
        print("  Note: 'suspicious/persistent' gaps are usually frozen deposits/withdrawals or a")
        print("  different token with the same ticker - not real profit. 'wallet_closed' = deposits or")
        print("  withdrawals were off at trade time (Binance checked live; Bybit only with an API key).")

    # ---------------- 3. Liquidations ----------------
    section("3. DeFi liquidations (Venus, BSC) - who is winning and how much")
    rows = c.execute("SELECT * FROM liq_events WHERE ts>=?", (since,)).fetchall()
    if not rows:
        print("  No liquidations recorded yet (they cluster around sharp price drops).")
    else:
        bonus = sum(r["est_net_bonus_usd"] for r in rows)
        gas = sum(r["gas_cost_usd"] for r in rows)
        print(f"  Liquidations: {len(rows)} over {strategy_days(c, "s3_liquidation", since):.1f} days   repaid: {inr(sum(r['repay_usd'] for r in rows))}")
        print(f"  Estimated bonus captured by liquidators: {inr(bonus)}   gas they paid: {inr(gas)}")
        print(f"  -> total pie {monthly(bonus - gas, strategy_days(c, "s3_liquidation", since))} (shared by ALL bots)")
        winners = Counter(r["tx_from"] for r in rows)
        top = winners.most_common(5)
        print(f"  Different winning bots: {len(winners)}")
        for addr, n in top:
            print(f"    {addr}  {n} wins ({n / len(rows):.0%})")
        print(f"  Median gas price paid: {statistics.median(r['gas_price_gwei'] for r in rows):.3f} gwei "
              f"(higher = they bid to be first)")

    # ---------------- 4. DEX ----------------
    section("4. DEX-to-DEX arbitrage (PancakeSwap / BiSwap / ApeSwap)")
    rows = c.execute("SELECT * FROM dex_episodes WHERE first_ts>=?", (since,)).fetchall()
    hb = c.execute("SELECT note FROM heartbeat WHERE strategy='s4_dex'").fetchone()
    if hb:
        print(f"  Scanner: {hb['note']}")
    if not rows:
        print("  No gaps profitable after gas seen yet.")
    else:
        one = [r for r in rows if r["blocks_open"] <= 1]
        tot = sum(r["best_net_usd"] for r in rows)
        print(f"  Profitable gaps (after gas): {len(rows)}   gone by next block checked: {len(one)} "
              f"({len(one) / len(rows):.0%})")
        print(f"  If we had won ALL of them: {inr(tot)}  {monthly(tot, strategy_days(c, "s4_dex", since))}")
        print(f"  Median gap value: ${statistics.median(r['best_net_usd'] for r in rows):.3f}   "
              f"median lifetime: {statistics.median(r['blocks_open'] for r in rows):.0f} blocks")
        print("  Top routes:", "; ".join(f"{k} ({n})" for k, n in
                                        Counter(r["route"] for r in rows).most_common(5)))
        print("  Note: gaps that vanish within 1 block were almost certainly taken by faster bots.")


    # ---------------- 5. Cross-exchange funding ----------------
    section("5. Cross-exchange funding (Delta / Binance / Bybit perps, same coin)")
    rows, carried = split_window(c.execute(
        "SELECT * FROM xfund_positions WHERE opened_at>=? OR status='open'", (since,)).fetchall(), since)
    if not rows:
        print("  No new positions in this window." if carried else "  No positions yet.")
    else:
        total = sum((r["pnl_usd"] if r["status"] == "closed" else r["mtm_pnl_usd"]) or 0 for r in rows)
        print(f"  Paper capital: {inr(XFUND['capital_usd'])}")
        print(f"  Positions: {sum(r['status'] == 'open' for r in rows)} open, "
              f"{sum(r['status'] == 'closed' for r in rows)} closed")
        print(f"  Funding collected (est.): {inr(sum(r['funding_usd'] for r in rows))}   "
              f"fees incl. GST: {inr(sum(r['fees_usd'] for r in rows))}")
        print(f"  Net P&L: {inr(total)}  {monthly(total, strategy_days(c, "s5_delta_funding", since))}")
        print(f"  Worst single-leg price move: {max(r['max_leg_move'] for r in rows):.1%}")
        for r in rows + carried:
            pnl = r["pnl_usd"] if r["status"] == "closed" else r["mtm_pnl_usd"]
            print(f"    {r['coin']:<8}{r['delta_side']:<6}{(r['base_ex'] or 'delta'):<8}vs {r['other_ex']:<8}{r['status']:<7} "
                  f"entry {r['entry_apr']:>7.0%} APR  funding ${r['funding_usd']:>7.3f}  P&L ${pnl:>7.3f}")


    # ---------------- 4b. size report + lifetime ----------------
    section("4b. DEX: profit by trade size and gap lifetime (every block replayed)")
    cov = dict(c.execute("SELECT status, SUM(to_block - from_block + 1) FROM dex_coverage WHERE ts>=? "
                         "GROUP BY status", (since,)).fetchall())
    total = sum(cov.values())
    if total:
        print(f"  Block coverage: {cov.get('ok', 0) / total:.1%} of {total:,} blocks replayed"
              + (f" ({cov.get('skipped', 0):,} skipped - see dex_coverage)" if cov.get("skipped") else ""))
    print("  Size     | blocks that ended with a gap | profitable after gas | best net at this size")
    for r in c.execute("SELECT size_inr, COUNT(*) n, SUM(net_usd > 0) ok, MAX(net_usd) best FROM dex_sizes "
                       "WHERE ts>=? GROUP BY size_inr ORDER BY size_inr", (since,)):
        print(f"  Rs {r['size_inr']:>7,} | {r['n']:>28} | {r['ok'] or 0:>20} | ${r['best']:.4f}")
    print("  Gap lifetime (consecutive blocks whose end state had the gap, complete episodes only):")
    for r in c.execute("SELECT blocks_open, COUNT(*) n FROM dex_gross_episodes WHERE first_ts>=? AND complete=1 "
                       "GROUP BY blocks_open ORDER BY blocks_open LIMIT 10", (since,)):
        print(f"    {r['blocks_open']:>3} block(s): {r['n']} gap(s)")

    # ---------------- 6. intra-block replay ----------------
    section("6. Intra-block replay (gaps INSIDE blocks, transaction by transaction)")
    rows = c.execute("SELECT * FROM intra_opps WHERE ts>=?", (since,)).fetchall()
    if not rows:
        print("  No profitable intra-block gaps yet.")
    else:
        taken = [r["txs_open"] for r in rows if r["txs_open"] is not None]
        tot = sum(r["net_usd"] for r in rows)
        print(f"  Profitable gaps: {len(rows)}   if we had won all: {inr(tot)}  "
              f"{monthly(tot, strategy_days(c, 's6_intrablock', since))}")
        print(f"  Closed in the same block: {sum(r['outcome'] == 'closed same block' for r in rows)}   "
              f"taken by the very next tx: {sum(t == 1 for t in taken)}   "
              f"median txs until taken: {statistics.median(taken) if taken else '-'}")
        print(f"  Median gap ${statistics.median(r['net_usd'] for r in rows):.4f}   "
              f"biggest ${max(r['net_usd'] for r in rows):.4f}")


    # ---------------- 7. paper execution ----------------
    section("7. Paper execution on a LOCAL BSC fork (fake funds - NOT real profit)")
    rows = c.execute("SELECT * FROM paper_exec WHERE ts>=? ORDER BY id", (since,)).fetchall()
    if not rows:
        print("  No opportunities received yet.")
    else:
        done = [r for r in rows if r["status"] == "EXECUTED"]
        att = [r for r in rows if r["status"] in ("EXECUTED", "REVERTED")]
        gas = [r["gas_used"] for r in done if r["gas_used"]]
        nets = [r["actual_net_usd"] for r in done]
        pred = sum(r["pred_net_usd"] for r in done)
        print(f"  Opportunities {len(rows)} | attempted {len(att)} | executed {len(done)} | "
              f"reverted {sum(r['status'] == 'REVERTED' for r in rows)} | "
              f"state not reproducible {sum(r['status'] == 'STATE NOT REPRODUCIBLE' for r in rows)} | "
              f"skipped {sum(r['status'] == 'SKIPPED' for r in rows)}")
        if done:
            print(f"  Predicted net (executed): ${pred:.4f}   actual paper net: ${sum(nets):.4f}   "
                  f"prediction error: ${sum(nets) - pred:+.4f}")
            print(f"  Paper net per trade: avg ${statistics.mean(nets):.4f}  median ${statistics.median(nets):.4f}")
            print(f"  Gas: avg {statistics.mean(gas):,.0f}  median {statistics.median(gas):,.0f}")
        reasons = {}
        for r in rows:
            if r["status"] != "EXECUTED":
                k = f"{r['status']}: {(r['reason'] or '')[:70]}"
                reasons[k] = reasons.get(k, 0) + 1
        for k, n in sorted(reasons.items(), key=lambda kv: -kv[1])[:8]:
            print(f"    {n:>4} x {k}")
        for k, r in enumerate([r for r in att][-10:], 1):
            print(f"\n  Opportunity #{k}  block {r['block']} tx {r['tx_index']}  {r['route']}")
            print(f"    Predicted: input ${r['amount_in_usd']:.2f}  gross ${r['pred_gross_usd']:.4f}  "
                  f"fees ${r['pred_fees_usd']:.4f}  gas ${r['pred_gas_usd']:.4f}  net ${r['pred_net_usd']:.4f}")
            if r["status"] == "EXECUTED":
                print(f"    Local fork: output {r['actual_out']:.8g} {r['token_in']}  gas {r['gas_used']:,} "
                      f"(${r['actual_gas_usd']:.4f})  net ${r['actual_net_usd']:.4f}  "
                      f"-> difference ${r['actual_net_usd'] - r['pred_net_usd']:+.4f}")
            else:
                print(f"    Local fork: REVERTED ({r['reason']}), gas {r['gas_used']:,}")


    # ---------------- 6/7 analysis ----------------
    from analysis_s6 import analyse
    A = analyse(c, since)
    section("6/7. Theoretical vs paper vs realized (DEX arbitrage)")
    print(f"  Raw routes {A['raw_routes']}  ->  unique opportunities {A['unique']}")
    print(f"  THEORETICAL OPPORTUNITY (best route each): ${A['theoretical_usd']:.2f}  "
          f"(top 2 = {A['top2_share']:.0%} of it, median ${A['median_unique_usd']:.3f})")
    print(f"  PAPER PROFIT (local fork, {A['paper_executed']} trades): ${A['paper_profit_usd']:.2f}  "
          f"(predicted ${A['paper_pred_usd']:.2f})")
    print("  REALIZED PROFIT: NOT MEASURED - live execution disabled; only this can prove profitability")
    print("  Capture funnel:")
    for stage, n, status in A["funnel"]:
        print(f"    {stage:<46} {'-' if n is None else n:>6}   {status}")
    L, R = A["latency"], A["race"]
    fs = lambda v: "-" if v is None else f"{v:.1f}s"
    print(f"  Race: same-block closure {R['same_block']}/{A['unique']}, next-tx {R['next_tx']}, "
          f"median txs open {R['median_txs_open']}")
    print(f"        detection latency p50 {fs(L['detect_p50'])} p90 {fs(L['detect_p90'])} | queue p50 {fs(L['queue_p50'])} "
          f"| executor p50 {fs(L['exec_p50'])} | submission NOT MEASURED")
    print(f"        gaps still open when we could have acted in real time: {A['survived']} of {A['unique']}")
    print(f"  Optimal trade size: p50 ${A['size_p50'] or 0:,.0f}  p90 ${A['size_p90'] or 0:,.0f}  p99 ${A['size_p99'] or 0:,.0f}")
    for r in A["ladder"]:
        cap = "unlimited" if r["cap_inr"] is None else f"Rs {r['cap_inr']:,}"
        print(f"    capital {cap:<12} fits {r['fits']:>3}/{A['unique']}  theoretical value capturable ${r['value']:.2f}")


if __name__ == "__main__":
    main()
