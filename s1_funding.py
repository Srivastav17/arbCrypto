"""Strategy 1 - Funding-rate arbitrage (paper).

Long spot + short perpetual of the same coin on the same exchange, so price moves
cancel out. When funding is positive, shorts get paid every funding interval.
Entries/exits use real top-of-book prices, real taker fees and the real funding
rates each exchange later settles (fetched from their public funding history).
"""
import time

import requests

from common import db, get_json, get_logger, heartbeat, mark_started
from config import FUNDING as CFG

log = get_logger("s1_funding")
HOURS_PER_YEAR = 24 * 365


class Binance:
    name = "binance"

    def __init__(self):
        self.s = requests.Session()
        self.vol, self.vol_ts = {}, 0
        self.intervals, self.int_ts = {}, 0

    def snapshot(self):
        now = time.time()
        if now - self.vol_ts > 600:
            self.vol = {t["symbol"]: float(t["quoteVolume"])
                        for t in get_json(self.s, "https://fapi.binance.com/fapi/v1/ticker/24hr")}
            self.vol_ts = now
        if now - self.int_ts > 3600:
            self.intervals = {x["symbol"]: float(x["fundingIntervalHours"])
                              for x in get_json(self.s, "https://fapi.binance.com/fapi/v1/fundingInfo")}
            self.int_ts = now
        prem = get_json(self.s, "https://fapi.binance.com/fapi/v1/premiumIndex")
        pbook = {b["symbol"]: b for b in get_json(self.s, "https://fapi.binance.com/fapi/v1/ticker/bookTicker")}
        sbook = {b["symbol"]: b for b in get_json(self.s, "https://api.binance.com/api/v3/ticker/bookTicker")}
        out = {}
        for p in prem:
            sym = p["symbol"]
            if not sym.endswith("USDT") or sym not in pbook or sym not in sbook or not p["lastFundingRate"]:
                continue
            out[sym] = {
                "rate": float(p["lastFundingRate"]),
                "interval_h": self.intervals.get(sym, 8.0),
                "mark": float(p["markPrice"]),
                "perp_bid": float(pbook[sym]["bidPrice"]), "perp_ask": float(pbook[sym]["askPrice"]),
                "spot_bid": float(sbook[sym]["bidPrice"]), "spot_ask": float(sbook[sym]["askPrice"]),
                "vol": self.vol.get(sym, 0.0),
            }
        return out

    def funding_history(self, symbol, since_ms):
        rows = get_json(self.s, "https://fapi.binance.com/fapi/v1/fundingRate",
                        {"symbol": symbol, "startTime": int(since_ms), "limit": 100})
        return [(r["fundingTime"] / 1000, float(r["fundingRate"]),
                 float(r["markPrice"]) if r.get("markPrice") else None) for r in rows]


class Bybit:
    name = "bybit"

    def __init__(self):
        self.s = requests.Session()
        self.intervals, self.int_ts = {}, 0

    def _instruments(self):
        out, cursor = {}, ""
        while True:
            j = get_json(self.s, "https://api.bybit.com/v5/market/instruments-info",
                         {"category": "linear", "limit": 1000, "cursor": cursor})
            for x in j["result"]["list"]:
                if x.get("fundingInterval"):
                    out[x["symbol"]] = float(x["fundingInterval"]) / 60.0
            cursor = j["result"].get("nextPageCursor")
            if not cursor:
                return out

    def snapshot(self):
        now = time.time()
        if now - self.int_ts > 3600:
            self.intervals = self._instruments()
            self.int_ts = now
        lin = get_json(self.s, "https://api.bybit.com/v5/market/tickers", {"category": "linear"})["result"]["list"]
        spot = {t["symbol"]: t for t in
                get_json(self.s, "https://api.bybit.com/v5/market/tickers", {"category": "spot"})["result"]["list"]}
        out = {}
        for t in lin:
            sym = t["symbol"]
            if not sym.endswith("USDT") or sym not in spot or not t.get("fundingRate"):
                continue
            try:
                out[sym] = {
                    "rate": float(t["fundingRate"]),
                    "interval_h": self.intervals.get(sym, 8.0),
                    "mark": float(t["markPrice"]),
                    "perp_bid": float(t["bid1Price"]), "perp_ask": float(t["ask1Price"]),
                    "spot_bid": float(spot[sym]["bid1Price"]), "spot_ask": float(spot[sym]["ask1Price"]),
                    "vol": float(t["turnover24h"]),
                }
            except (ValueError, KeyError):
                continue
        return out

    def funding_history(self, symbol, since_ms):
        j = get_json(self.s, "https://api.bybit.com/v5/market/funding/history",
                     {"category": "linear", "symbol": symbol, "startTime": int(since_ms),
                      "endTime": int(time.time() * 1000), "limit": 200})
        return [(int(r["fundingRateTimestamp"]) / 1000, float(r["fundingRate"]), None)
                for r in j["result"]["list"]]


def apr(d):
    return d["rate"] * (HOURS_PER_YEAR / d["interval_h"])


def valid(d):
    return all(d[k] > 0 for k in ("perp_bid", "perp_ask", "spot_bid", "spot_ask"))


def accrue(conn, ex, p, data):
    """Add any funding the exchange has settled for this position since we last checked."""
    try:
        history = ex.funding_history(p["symbol"], (p["last_funding_ts"] or p["opened_at"]) * 1000 + 1)
    except Exception as e:   # one symbol's history failing must not block the whole exchange
        log.warning("%s %s funding history failed: %s", ex.name, p["symbol"], e)
        return
    for ts, rate, mark in history:
        if ts <= p["opened_at"]:
            continue
        px = mark or (data.get(p["symbol"], {}).get("mark")) or p["perp_entry"]
        amount = p["qty"] * px * rate  # short perp receives positive funding
        cur = conn.execute("INSERT OR IGNORE INTO funding_payments (position_id, ts, rate, amount_usd) "
                           "VALUES (?,?,?,?)", (p["id"], ts, rate, amount))
        if cur.rowcount:
            conn.execute("UPDATE funding_positions SET funding_usd=funding_usd+?, "
                         "last_funding_ts=MAX(COALESCE(last_funding_ts, 0), ?) WHERE id=?", (amount, ts, p["id"]))
            log.info("%s %s funding settled rate=%.5f%% amount=$%.4f", ex.name, p["symbol"], rate * 100, amount)
    conn.commit()


def get_pos(conn, pid):
    return conn.execute("SELECT * FROM funding_positions WHERE id=?", (pid,)).fetchone()


def run_cycle(conn, ex, state):
    fee = CFG["fees"][ex.name]
    data = ex.snapshot()
    notional = CFG["capital_usd_per_exchange"] / (2 * CFG["max_positions"])
    open_pos = conn.execute("SELECT * FROM funding_positions WHERE exchange=? AND status='open'",
                            (ex.name,)).fetchall()

    # --- accrue settled funding (check history every 10 minutes) ---
    if time.time() - state.get("hist_ts", 0) > 600:
        for p in open_pos:
            accrue(conn, ex, p, data)
        state["hist_ts"] = time.time()
        open_pos = [get_pos(conn, p["id"]) for p in open_pos]

    # --- mark-to-market + exits ---
    missing = state.setdefault("missing", {})
    for p in open_pos:
        d = data.get(p["symbol"])
        if not d or not valid(d):
            missing[p["id"]] = missing.get(p["id"], 0) + 1
            if missing[p["id"]] >= 30:   # ~30 min without prices: delisted or halted
                conn.execute("UPDATE funding_positions SET status='closed', closed_at=?, pnl_usd=mtm_pnl_usd, "
                             "close_reason='no market data for 30 min (delisted/halted?) - closed at last value' "
                             "WHERE id=?", (time.time(), p["id"]))
                log.warning("%s %s closed: no market data for 30 min", ex.name, p["symbol"])
            continue
        missing.pop(p["id"], None)
        exit_fees = p["qty"] * (d["spot_bid"] * fee["spot"] + d["perp_ask"] * fee["perp"])
        price_pnl = p["qty"] * (d["spot_bid"] - p["spot_entry"]) + p["qty"] * (p["perp_entry"] - d["perp_ask"])
        mtm = price_pnl + p["funding_usd"] - p["fees_usd"] - exit_fees
        up_move = max(p["max_up_move"], d["mark"] / p["perp_entry"] - 1)
        low = p["low_count"] + 1 if apr(d) < CFG["exit_apr"] else 0
        if low >= CFG["exit_confirmations"]:
            accrue(conn, ex, p, data)   # collect any settlement since the last history check
            p = get_pos(conn, p["id"])
            mtm = price_pnl + p["funding_usd"] - p["fees_usd"] - exit_fees
            conn.execute("UPDATE funding_positions SET status='closed', closed_at=?, spot_exit=?, perp_exit=?, "
                         "fees_usd=fees_usd+?, pnl_usd=?, mtm_pnl_usd=?, max_up_move=?, low_count=?, "
                         "close_reason=? WHERE id=?",
                         (time.time(), d["spot_bid"], d["perp_ask"], exit_fees, mtm, mtm, up_move, low,
                          f"funding fell to {apr(d):.1%} APR", p["id"]))
            log.info("%s CLOSE %s pnl=$%.4f (funding $%.4f)", ex.name, p["symbol"], mtm, p["funding_usd"])
        else:
            conn.execute("UPDATE funding_positions SET mtm_pnl_usd=?, max_up_move=?, low_count=? WHERE id=?",
                         (mtm, up_move, low, p["id"]))
    conn.commit()

    # --- entries ---
    held = {r["symbol"] for r in conn.execute(
        "SELECT symbol FROM funding_positions WHERE exchange=? AND status='open'", (ex.name,))}
    slots = CFG["max_positions"] - len(held)
    if slots <= 0:
        return len(held), None
    cands = []
    round_trip_fees = 2 * (fee["spot"] + fee["perp"])
    for sym, d in data.items():
        if sym in held or not valid(d) or d["vol"] < CFG["min_perp_volume_usd"] or d["rate"] <= 0:
            continue
        if apr(d) < CFG["entry_apr"]:
            continue
        spreads = (d["spot_ask"] - d["spot_bid"]) / d["spot_ask"] + (d["perp_ask"] - d["perp_bid"]) / d["perp_ask"]
        basis = d["perp_bid"] / d["spot_ask"] - 1           # captured if spot & perp converge
        income = d["rate"] * CFG["expected_hold_hours"] / d["interval_h"]
        edge = income + basis - round_trip_fees - spreads
        if edge > 0:
            cands.append((edge, sym, d))
    # near-equal edges (many coins sit at the standard 0.01%/8h) -> prefer the most liquid coin
    cands.sort(key=lambda c: (round(c[0], 3), c[2]["vol"]), reverse=True)
    best = cands[0][1] if cands else None
    for edge, sym, d in cands[:slots]:
        qty = notional / d["spot_ask"]
        entry_fees = qty * (d["spot_ask"] * fee["spot"] + d["perp_bid"] * fee["perp"])
        conn.execute("INSERT INTO funding_positions (exchange, symbol, opened_at, qty, notional_usd, spot_entry, "
                     "perp_entry, entry_apr, fees_usd, last_funding_ts, status) VALUES (?,?,?,?,?,?,?,?,?,?, 'open')",
                     (ex.name, sym, time.time(), qty, notional, d["spot_ask"], d["perp_bid"], apr(d),
                      entry_fees, time.time()))
        log.info("%s OPEN %s funding=%.1f%% APR expected edge=%.3f%% notional=$%.0f",
                 ex.name, sym, apr(d) * 100, edge * 100, notional)
    conn.commit()
    return len(held) + min(slots, len(cands)), best


def main():
    conn = db()
    exchanges = [Binance(), Bybit()]
    states = {e.name: {} for e in exchanges}
    mark_started(conn, "s1_funding")
    log.info("funding paper bot started")
    while True:
        notes = []
        for ex in exchanges:
            try:
                n, best = run_cycle(conn, ex, states[ex.name])
                notes.append(f"{ex.name}:{n} open")
            except Exception as e:  # keep running on transient API errors
                log.warning("%s cycle error: %s", ex.name, e)
                notes.append(f"{ex.name}:error")
        heartbeat(conn, "s1_funding", " ".join(notes))
        time.sleep(CFG["poll_seconds"])


if __name__ == "__main__":
    from common import init_db
    init_db()
    main()
