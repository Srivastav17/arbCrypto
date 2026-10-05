"""Strategy 2 - Cross-exchange spot arbitrage, Binance vs Bybit (paper).

Assumes USDT and coins are pre-funded on both exchanges, so buy and sell happen
at the same moment. Every cycle scans top-of-book for all common USDT pairs; any
gap bigger than fees is re-checked against the real order book (which also adds
real network delay) and simulated at several trade sizes.
"""
import hashlib
import hmac
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from common import db, get_json, get_logger, get_state, heartbeat, mark_started, set_state
from config import CROSS as CFG
from s2_inventory import Ledger, choose_size

log = get_logger("s2_cross")
FEE = CFG["fees"]


def fetch_tops(s_bin, s_byb):
    b = {x["symbol"]: (float(x["bidPrice"]), float(x["askPrice"]))
         for x in get_json(s_bin, "https://api.binance.com/api/v3/ticker/bookTicker")}
    y = {}
    for x in get_json(s_byb, "https://api.bybit.com/v5/market/tickers", {"category": "spot"})["result"]["list"]:
        try:
            y[x["symbol"]] = (float(x["bid1Price"]), float(x["ask1Price"]), float(x["turnover24h"]))
        except (ValueError, KeyError):
            pass
    return b, y


def fetch_book(session, ex, sym):
    if ex == "binance":
        j = get_json(session, "https://api.binance.com/api/v3/depth", {"symbol": sym, "limit": 50})
        return [(float(p), float(q)) for p, q in j["bids"]], [(float(p), float(q)) for p, q in j["asks"]]
    j = get_json(session, "https://api.bybit.com/v5/market/orderbook",
                 {"category": "spot", "symbol": sym, "limit": 50})["result"]
    return [(float(p), float(q)) for p, q in j["b"]], [(float(p), float(q)) for p, q in j["a"]]


# Networks both Binance and Bybit support for most tokens (used when Bybit's list cannot be checked)
COMMON_NETWORKS = {"BSC", "ETH", "ARBITRUM", "OPTIMISM", "MATIC", "SOL", "TRX", "AVAXC", "BASE"}
# The exchanges name some networks differently; map both to Binance's names so routes can be matched
NETWORK_ALIASES = {"ARBI": "ARBITRUM", "ARBONE": "ARBITRUM", "OP": "OPTIMISM", "POLYGON": "MATIC",
                   "BEP20": "BSC", "BNB SMART CHAIN": "BSC", "ERC20": "ETH", "TRC20": "TRX",
                   "CAVAX": "AVAXC", "AVAX-C": "AVAXC", "AVAXC-CHAIN": "AVAXC"}


def network(name):
    n = str(name).strip().upper()
    return NETWORK_ALIASES.get(n, n)


class WithdrawFees:
    """Real withdrawal fees per coin and network.
    Binance: public fee list (refreshed hourly). Bybit: exact only with a read-only API key
    (BYBIT_API_KEY / BYBIT_API_SECRET); otherwise a configurable estimate per withdrawal."""

    def __init__(self):
        self.s = requests.Session()
        self.binance, self.bybit, self.ts = {}, {}, 0

    def refresh(self):
        if time.time() - self.ts < 600 and self.binance:   # also wallet status - keep it fresh
            return
        try:
            data = get_json(self.s, "https://www.binance.com/bapi/capital/v1/public/capital/getNetworkCoinAll",
                            timeout=20)["data"]
            self.binance = {c["coin"]: {network(n["network"]): {"fee": float(n["withdrawFee"]),
                                                       "out": n.get("withdrawEnable", False),
                                                       "in": n.get("depositEnable", False)}
                                        for n in c.get("networkList", [])} for c in data}
        except Exception as e:
            log.warning("Binance withdrawal fee list unavailable (%s) - keeping previous values", e)
        key, secret = os.environ.get("BYBIT_API_KEY"), os.environ.get("BYBIT_API_SECRET")
        if key and secret:
            try:
                ts, recv = str(int(time.time() * 1000)), "10000"
                sign = hmac.new(secret.encode(), (ts + key + recv).encode(), hashlib.sha256).hexdigest()
                rows = self.s.get("https://api.bybit.com/v5/asset/coin/query-info", timeout=20, headers={
                    "X-BAPI-API-KEY": key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": recv,
                    "X-BAPI-SIGN": sign}).json()["result"]["rows"]
                self.bybit = {r["coin"]: {network(ch["chain"]): {"fee": float(ch.get("withdrawFee") or 0),
                                                       "out": ch.get("chainWithdraw") == "1",
                                                       "in": ch.get("chainDeposit") == "1"}
                                          for ch in r.get("chains", [])} for r in rows}
            except Exception as e:
                log.warning("Bybit withdrawal fees unavailable (%s) - using the estimate", e)
        self.ts = time.time()

    def transfer(self, coin, src, dst, price):
        """Cheapest way to move `coin` from exchange src to dst: (usd, description)."""
        books = {"binance": self.binance, "bybit": self.bybit}
        src_nets, dst_nets = books[src].get(coin, {}), books[dst].get(coin, {})
        verified = bool(self.bybit)   # with Bybit data we can check both ends of every network
        options = []
        for net, info in src_nets.items():
            if not info["out"]:
                continue
            if verified and not dst_nets.get(net, {}).get("in"):
                continue          # destination does not accept this network
            if not verified and net not in COMMON_NETWORKS:
                continue          # cannot confirm the other exchange supports it - stick to common networks
            options.append((info["fee"] * price, f"{src} {coin} via {net}"))
        if options:
            return min(options)
        if src == "bybit" and not verified:
            # no Bybit API key: estimate, never below Binance's own fee on the cheapest common network
            ref = [i["fee"] * price for n, i in self.binance.get(coin, {}).items()
                   if i["out"] and n in COMMON_NETWORKS]
            est = max(CFG["bybit_withdraw_fee_usd"], min(ref) if ref else 0.0)
            return est, f"bybit {coin} (estimate, no API key)"
        return CFG["withdraw_fee_usd"]["default"], f"{src} {coin} (no fee data - fallback)"

    def route_status(self, coin, src, dst):
        """'' if `coin` can leave src and arrive at dst (or that cannot be checked), else why not.
        Bybit's side is only known with a read-only API key. Network names are not matched across exchanges
        (they differ, e.g. ARBITRUM vs ARBI), so only 'any network open' is checked on each side."""
        books = {"binance": self.binance, "bybit": self.bybit}
        s, d = books[src].get(coin), books[dst].get(coin)
        if s and not any(i["out"] for i in s.values()):
            return f"{src} {coin} withdrawals off"
        if d and not any(i["in"] for i in d.values()):
            return f"{dst} {coin} deposits off"
        return ""

    def wallet_issue(self, sym, buy_ex, sell_ex):
        """A trade leaves coin on buy_ex and USDT on sell_ex; rebalancing must move both back."""
        return self.route_status(sym[:-4], buy_ex, sell_ex) or self.route_status("USDT", sell_ex, buy_ex)

    def rebalance(self, sym, direction, price):
        """direction +1: coins piled up on Bybit -> coin Bybit->Binance, USDT Binance->Bybit; -1: the reverse."""
        coin = sym[:-4]
        src, dst = ("bybit", "binance") if direction > 0 else ("binance", "bybit")
        c_usd, c_txt = self.transfer(coin, src, dst, price)
        u_usd, u_txt = self.transfer("USDT", dst, src, 1.0)
        return c_usd + u_usd, f"{c_txt} ${c_usd:.3f} + {u_txt} ${u_usd:.3f}"


class Inventory:
    """Strategy 2 inventory: four balances per coin (s2_inventory.Ledger), persisted in the state table."""

    def __init__(self, conn, fees):
        self.conn, self.fees = conn, fees
        self.led = Ledger(json.loads(get_state(conn, "cross_ledger") or "{}"))

    def save(self):
        set_state(self.conn, "cross_ledger", self.led.dumps())

    def pending_cost(self, sym, price):
        """Share of the next rebalance already used up (imbalance x the cost of that rebalance)."""
        share = self.led.imbalance_share(sym, price)
        if share <= 0:
            return 0.0, ""
        eff = self.led.effective(sym)
        b, y = eff["binance"], eff["bybit"]
        c_src, c_dst = ("binance", "bybit") if b["coin"] > y["coin"] else ("bybit", "binance")
        u_src, u_dst = ("binance", "bybit") if b["usdt"] > y["usdt"] else ("bybit", "binance")
        c_usd, c_how = self.fees.transfer(sym[:-4], c_src, c_dst, price)
        u_usd, u_how = self.fees.transfer("USDT", u_src, u_dst, 1.0)
        return share * (c_usd + u_usd), f"{c_how} + {u_how}"

    def summarize(self, prices):
        """Per coin: trades, gross trade profit, rebalancing paid / pending, inventory price P&L, portfolio P&L."""
        out = {}
        self.led.settle()
        for sym, st in self.led.s.items():
            price = prices.get(sym) or st["p0"]
            n, profit, capped, rejected = self.conn.execute(
                "SELECT COALESCE(SUM(confirmed=1 AND flag=''), 0), "
                "COALESCE(SUM(CASE WHEN confirmed=1 AND flag='' THEN net_profit_usd END), 0), "
                "COALESCE(SUM(cap_reason LIKE 'capped%' OR cap_reason LIKE 'historical: capped%'), 0), "
                "COALESCE(SUM(cap_reason LIKE 'rejected%' OR cap_reason LIKE 'historical: rejected%'), 0) "
                "FROM cross_opps WHERE symbol=? AND flag=''", (sym,)).fetchone()
            paid = self.conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM cross_rebalances WHERE symbol=?",
                                     (sym,)).fetchone()[0]
            pending, how = self.pending_cost(sym, price)
            now_v, start_v = self.led.portfolio(sym, price)
            out[sym] = {"trades": n, "trade_profit": profit, "rebal_paid": paid, "rebal_pending": pending,
                        "price_pnl": (now_v - start_v) - profit + paid, "portfolio_pnl": now_v - start_v,
                        "net": profit - paid - pending, "capped": capped, "rejected": rejected,
                        "pending_detail": how,
                        "balances": {e: {"coin": round(st["bal"][e]["coin"], 8), "usdt": round(st["bal"][e]["usdt"], 4)}
                                     for e in ("binance", "bybit")},
                        "in_transit": len(st["transit"])}
        set_state(self.conn, "cross_inventory_summary", json.dumps(out))
        return out


def rebalance_summary(conn, since=0):
    """(rebalancing already paid, share of the next rebalance already used up, inventory price P&L)."""
    paid = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM cross_rebalances WHERE ts>=?", (since,)).fetchone()[0]
    per_coin = json.loads(get_state(conn, "cross_inventory_summary") or "{}")
    return (paid, sum(c["rebal_pending"] for c in per_coin.values()),
            sum(c["price_pnl"] for c in per_coin.values()))


def robustness(conn, days, since=0, top_n=2, big_gap=0.01):
    """Is the profit broad, or carried by a few flash gaps? And what does it return on the inventory it needs?
    net_ex_top = clean trades minus the top_n biggest, minus ALL rebalancing (conservative).
    Capital = 4 x inventory_usd_per_coin for every coin given inventory (it must be pre-funded to catch a gap)."""
    rows = conn.execute("SELECT net_profit_usd, gross_top FROM cross_opps WHERE ts>=? AND confirmed=1 AND flag=''",
                        (since,)).fetchall()
    profits = sorted((r[0] for r in rows), reverse=True)
    total, top = sum(profits), sum(profits[:top_n])
    paid, pending, _ = rebalance_summary(conn, since)
    if since:
        pending = 0.0      # pending is an all-time figure - never mix it into a time window
    net = total - paid - pending
    coins = len(json.loads(get_state(conn, "cross_inventory_summary") or "{}"))
    capital = coins * 4 * CFG["inventory_usd_per_coin"]
    return {"top_n": top_n, "net_ex_top": total - top - paid - pending,
            "top_share": top / total if total > 0 else 0.0,
            "big_gaps": sum(r[1] >= big_gap for r in rows), "big_gap": big_gap,
            "big_gaps_per_day": sum(r[1] >= big_gap for r in rows) / days if days >= 1 else None,
            "coins": coins, "capital": capital,
            "apr": net / capital * 365 / days if capital and days >= 1 else None}


def cap_counts(conn, since=0):
    """(trades capped by inventory, trades rejected by inventory) - live and historical recalculation."""
    return conn.execute("SELECT COALESCE(SUM(cap_reason LIKE 'capped%' OR cap_reason LIKE 'historical: capped%'), 0), "
                        "COALESCE(SUM(cap_reason LIKE 'rejected%' OR cap_reason LIKE 'historical: rejected%'), 0) "
                        "FROM cross_opps WHERE ts>=? AND flag=''", (since,)).fetchone()


def main():
    conn = db()
    s_bin, s_byb = requests.Session(), requests.Session()
    vol_bin, vol_ts = {}, 0
    episodes = {}   # (sym, buy_ex) -> first_seen
    last_seen = {}  # (sym, buy_ex) -> last time the gap was above fees
    last_check = {}  # (sym, buy_ex) -> last order-book check
    traded = {}      # (sym, buy_ex) -> (row id, flagged) for the currently open gap
    blocked = set()  # (sym, buy_ex) already recorded as rejected by inventory during the currently open gap
    pool = ThreadPoolExecutor(4)
    mark_started(conn, "s2_cross")
    fees = WithdrawFees()
    fees.refresh()
    b0, _ = fetch_tops(s_bin, s_byb)
    mids = {k: (v[0] + v[1]) / 2 for k, v in b0.items() if v[0] > 0 and v[1] > 0}
    inventory = Inventory(conn, fees)
    inventory.summarize(mids)   # costs must be known before the dashboard shows any profit
    log.info("cross-exchange paper bot started")
    cycles = 0
    while True:
        t0 = time.time()
        try:
            if t0 - vol_ts > 600:
                vol_bin = {x["symbol"]: float(x["quoteVolume"])
                           for x in get_json(s_bin, "https://api.binance.com/api/v3/ticker/24hr")}
                vol_ts = t0
            b, y = fetch_tops(s_bin, s_byb)
            mids = {k: (v[0] + v[1]) / 2 for k, v in b.items() if v[0] > 0 and v[1] > 0}
            cands, seen = [], set()
            for sym, (bb, ba) in b.items():
                if not sym.endswith("USDT") or sym not in y:
                    continue
                yb, ya, yvol = y[sym]
                if min(bb, ba, yb, ya) <= 0 or yvol < CFG["min_volume_usd"] or \
                        vol_bin.get(sym, 0) < CFG["min_volume_usd"]:
                    continue
                for buy_ex, ask, sell_ex, bid in (("bybit", ya, "binance", bb), ("binance", ba, "bybit", yb)):
                    gross = bid / ask - 1
                    if gross > FEE[buy_ex] + FEE[sell_ex]:
                        key = (sym, buy_ex)
                        seen.add(key)
                        episodes.setdefault(key, t0)
                        last_seen[key] = t0
                        cands.append((gross, sym, buy_ex, sell_ex))
            # a gap that dips below fees for a few polls is still the same gap - keep it for a grace period
            for key in list(episodes):
                if key not in seen and t0 - last_seen[key] > CFG["episode_grace_seconds"]:
                    del episodes[key], last_seen[key]
                    traded.pop(key, None)
                    blocked.discard(key)

            # a gap that stays open is traded once; if it lingers it is flagged, not re-counted
            for key, (row_id, flagged) in list(traded.items()):
                if not flagged and t0 - episodes[key] > CFG["persistent_seconds"]:
                    cur = conn.execute("UPDATE cross_opps SET flag='persistent' WHERE id=? AND flag=''", (row_id,))
                    if cur.rowcount:   # it had been counted as a clean trade - reverse its inventory move
                        delta = conn.execute("SELECT inv_delta FROM cross_opps WHERE id=?", (row_id,)).fetchone()[0]
                        if delta:
                            inventory.led.undo(key[0], json.loads(delta))
                            inventory.save()
                    traded[key] = (row_id, True)

            cands.sort(reverse=True)
            ready = [c for c in cands if (c[1], c[2]) not in traded
                     and t0 - last_check.get((c[1], c[2]), 0) >= CFG["cooldown_seconds"]]
            for gross, sym, buy_ex, sell_ex in ready[:CFG["max_depth_checks_per_cycle"]]:
                key = (sym, buy_ex)
                f_buy = pool.submit(fetch_book, s_bin if buy_ex == "binance" else s_byb, buy_ex, sym)
                f_sell = pool.submit(fetch_book, s_bin if sell_ex == "binance" else s_byb, sell_ex, sym)
                try:
                    _, asks = f_buy.result()
                    bids, _ = f_sell.result()
                except Exception as e:
                    log.warning("book fetch %s failed: %s", sym, e)
                    continue
                age = t0 - episodes[key]
                flag = ""
                if gross > CFG["suspicious_gap"]:
                    flag = "suspicious_gap"
                elif age > CFG["persistent_seconds"]:
                    flag = "persistent"
                elif conn.execute("SELECT 1 FROM cross_opps WHERE symbol=? AND buy_ex=? AND flag IN "
                                  "('persistent','repeat') AND ts>?", (sym, buy_ex, t0 - 86400)).fetchone():
                    flag = "repeat"  # same route was a stuck gap in the last 24h - not fresh profit
                wallet = fees.wallet_issue(sym, buy_ex, sell_ex)
                if wallet and not flag:
                    flag = "wallet_closed"   # the gap is real but the coins could not be moved back
                led = inventory.led
                led.ensure(sym, mids.get(sym) or (asks[0][0] if asks else 0))
                led.settle(t0)
                usdt_avail, coin_avail = led.available(sym, buy_ex, sell_ex)
                req, ex, reason = choose_size(asks, bids, FEE[buy_ex], FEE[sell_ex], usdt_avail, coin_avail)
                last_check[key] = t0
                if req is None:
                    continue
                limited = ex is None or (reason.startswith("capped") and ex["net"] <= 0)
                if limited and key in blocked:        # already recorded as rejected/capped in this episode - keep
                    continue                          # waiting quietly (a rebalance may arrive), do not count it again
                if limited:
                    blocked.add(key)
                if reason:
                    log.info("TRADE_%s %s buy %s sell %s requested=$%.0f available_buy_usdt=$%.2f "
                             "available_sell_coin=%.6g executed=%s", "CAPPED" if ex else "REJECTED", sym, buy_ex,
                             sell_ex, req["size"], usdt_avail, coin_avail, f"${ex['size']:.2f}" if ex else "none")
                use = ex or req                       # rejected rows keep the requested numbers, never count
                confirmed = int(ex is not None and ex["net"] > 0)
                cur = conn.execute("INSERT INTO cross_opps (ts, symbol, buy_ex, sell_ex, gross_top, size_usd, "
                                   "net_profit_usd, net_pct, confirmed, episode_age_s, flag, requested_size_usd, "
                                   "requested_net_usd, cap_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (t0, sym, buy_ex, sell_ex, gross, use["size"], use["net"], use["net"] / use["size"],
                                    confirmed, age, flag, req["size"], req["net"], reason))
                conn.commit()
                if confirmed:
                    traded[key] = (cur.lastrowid, bool(flag))
                    if not flag:
                        delta = led.apply_trade(sym, buy_ex, sell_ex, ex)
                        conn.execute("UPDATE cross_opps SET inv_delta=? WHERE id=?", (json.dumps(delta), cur.lastrowid))
                        price = mids.get(sym) or ex["size"] / max(ex["qty"], 1e-18)
                        if led.needs_rebalance(sym, price):
                            rb = led.rebalance(sym, price, fees, t0)
                            if rb:
                                conn.execute("INSERT INTO cross_rebalances (ts, symbol, moved_usd, cost_usd, detail) "
                                             "VALUES (?,?,?,?,?)", (t0, sym, rb[1], rb[0], rb[2]))
                                log.info("REBALANCE %s: moved $%.0f, fees $%.3f (%s), in transit %d min", sym,
                                         rb[1], rb[0], rb[2], CFG["rebalance_minutes"])
                        inventory.save()
                        conn.commit()
                    log.info("TRADE %s buy %s sell %s size=$%.2f (requested $%.0f) net=$%.3f gross=%.2f%% %s %s",
                             sym, buy_ex, sell_ex, ex["size"], req["size"], ex["net"], gross * 100, flag, wallet)
            conn.commit()
            cycles += 1
            if cycles % 30 == 0:
                fees.refresh()
                inventory.summarize(mids)
                heartbeat(conn, "s2_cross", f"{len(cands)} gaps>fees this cycle")
        except Exception as e:
            log.warning("cycle error: %s", e)
        time.sleep(max(0.0, CFG["poll_seconds"] - (time.time() - t0)))


if __name__ == "__main__":
    from common import init_db
    init_db()
    main()
