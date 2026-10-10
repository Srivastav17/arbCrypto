"""Strategy 5 - Cross-exchange funding arbitrage: Delta India, Binance and Bybit perps (paper).

Same coin on two exchanges, opposite sides, so price moves cancel. Earns the
DIFFERENCE between the two funding rates (e.g. Delta pays longs while Binance
pays shorts). Funding is accrued continuously from the live rates each cycle
(an estimate - exchanges settle every few hours), with real top-of-book prices,
taker fees, and 18% GST on Delta's fees.
"""
import json
import time

import requests

from common import db, get_json, get_logger, heartbeat, mark_started, set_state
from config import XFUND as CFG

log = get_logger("s5_delta_funding")


def delta_snapshot(s):
    out = {}
    for t in get_json(s, "https://api.india.delta.exchange/v2/tickers",
                      {"contract_types": "perpetual_futures"}, timeout=20)["result"]:
        q = t.get("quotes") or {}
        try:
            coin = t["underlying_asset_symbol"]
            if not t["symbol"].endswith("USD") or t.get("product_trading_status") != "operational":
                continue
            cv, mark = float(t.get("contract_value") or 0), float(t["mark_price"])
            out[coin] = {
                "rate_h": float(t["funding_rate"]) / 100 / 8,   # Delta: % per 8h
                "bid": float(q["best_bid"]), "ask": float(q["best_ask"]),
                "bid_usd": float(q.get("bid_size") or 0) * cv * mark,   # sizes are in contracts
                "ask_usd": float(q.get("ask_size") or 0) * cv * mark,
                "mark": mark, "vol": float(t.get("turnover_usd") or 0),
                "symbol": t["symbol"], "cv": cv,
            }
        except (TypeError, ValueError, KeyError):
            continue
    return out


class Others:
    def __init__(self):
        self.s = requests.Session()
        self.bin_vol, self.bin_int, self.ts_vol, self.ts_int = {}, {}, 0, 0
        self.byb_int, self.ts_byb = {}, 0
        self.missing = {}   # position id -> cycles without market data
        self.streak = {}    # (coin, base, other, side) -> APRs seen on consecutive scans

    def binance(self):
        now = time.time()
        if now - self.ts_vol > 600:
            self.bin_vol = {t["symbol"]: float(t["quoteVolume"])
                            for t in get_json(self.s, "https://fapi.binance.com/fapi/v1/ticker/24hr")}
            self.ts_vol = now
        if now - self.ts_int > 3600:
            self.bin_int = {x["symbol"]: float(x["fundingIntervalHours"])
                            for x in get_json(self.s, "https://fapi.binance.com/fapi/v1/fundingInfo")}
            self.ts_int = now
        book = {b["symbol"]: b for b in get_json(self.s, "https://fapi.binance.com/fapi/v1/ticker/bookTicker")}
        out = {}
        for p in get_json(self.s, "https://fapi.binance.com/fapi/v1/premiumIndex"):
            sym = p["symbol"]
            if not sym.endswith("USDT") or sym not in book or not p["lastFundingRate"]:
                continue
            b = book[sym]
            out[sym[:-4]] = {"rate_h": float(p["lastFundingRate"]) / self.bin_int.get(sym, 8.0),
                             "bid": float(b["bidPrice"]), "ask": float(b["askPrice"]),
                             "bid_usd": float(b["bidQty"]) * float(b["bidPrice"]),
                             "ask_usd": float(b["askQty"]) * float(b["askPrice"]),
                             "mark": float(p["markPrice"]), "vol": self.bin_vol.get(sym, 0.0)}
        return out

    def bybit(self):
        now = time.time()
        if now - self.ts_byb > 3600:
            self.byb_int, cursor = {}, ""
            while True:
                j = get_json(self.s, "https://api.bybit.com/v5/market/instruments-info",
                             {"category": "linear", "limit": 1000, "cursor": cursor})
                for x in j["result"]["list"]:
                    if x.get("fundingInterval"):
                        self.byb_int[x["symbol"]] = float(x["fundingInterval"]) / 60
                cursor = j["result"].get("nextPageCursor")
                if not cursor:
                    break
            self.ts_byb = now
        out = {}
        for t in get_json(self.s, "https://api.bybit.com/v5/market/tickers", {"category": "linear"})["result"]["list"]:
            sym = t["symbol"]
            if not sym.endswith("USDT") or not t.get("fundingRate"):
                continue
            try:
                out[sym[:-4]] = {"rate_h": float(t["fundingRate"]) / self.byb_int.get(sym, 8.0),
                                 "bid": float(t["bid1Price"]), "ask": float(t["ask1Price"]),
                                 "bid_usd": float(t["bid1Size"]) * float(t["bid1Price"]),
                                 "ask_usd": float(t["ask1Size"]) * float(t["ask1Price"]),
                                 "mark": float(t["markPrice"]), "vol": float(t["turnover24h"])}
            except (ValueError, KeyError):
                continue
        return out


def fee_rate(ex):
    f = CFG["fees"][ex]
    return f * (1 + CFG["delta_gst"]) if ex == "delta" else f


def book_levels(session, ex, coin, info):
    """Order book as ([(price, coins)] bids, asks) for one perp."""
    if ex == "delta":
        r = get_json(session, f"https://api.india.delta.exchange/v2/l2orderbook/{info['symbol']}")["result"]
        conv = lambda rows: [(float(x["price"]), float(x["size"]) * info["cv"]) for x in rows]
        return conv(r["buy"]), conv(r["sell"])
    if ex == "binance":
        r = get_json(session, "https://fapi.binance.com/fapi/v1/depth", {"symbol": coin + "USDT", "limit": 20})
        return ([(float(p), float(q)) for p, q in r["bids"]], [(float(p), float(q)) for p, q in r["asks"]])
    r = get_json(session, "https://api.bybit.com/v5/market/orderbook",
                 {"category": "linear", "symbol": coin + "USDT", "limit": 25})["result"]
    return ([(float(p), float(q)) for p, q in r["b"]], [(float(p), float(q)) for p, q in r["a"]])


def fill_price(levels, usd):
    """Average price to trade `usd` of notional through the book, or None if the book is too thin."""
    spent = qty = 0.0
    for price, size in levels:
        take = min(size, (usd - spent) / price)
        spent += take * price
        qty += take
        if spent >= usd * 0.999:
            return spent / qty
    return None


# (base exchange, other exchange). The base leg is stored in the delta_* columns.
PAIRS = [("delta", "binance"), ("delta", "bybit"), ("binance", "bybit")]


def min_volume(ex):
    return CFG["min_delta_volume_usd"] if ex == "delta" else CFG["min_other_volume_usd"]


def leg_prices(side, d, o, closing=False):
    """Prices we trade at. side = base leg's side ('long'/'short'); the other exchange takes the opposite."""
    buy_base = (side == "long") != closing
    return (d["ask"] if buy_base else d["bid"]), (o["bid"] if buy_base else o["ask"])


PAPER_LOG = """
CREATE TABLE IF NOT EXISTS s5_paper_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, event TEXT, position_id INTEGER, coin TEXT, base_ex TEXT,
    other_ex TEXT, side TEXT, qty REAL, notional_usd REAL, base_price REAL, other_price REAL, fees_usd REAL,
    funding_usd REAL, pnl_usd REAL, apr REAL, edge REAL, reason TEXT, orders TEXT, inputs TEXT
);
"""


def paper_log(conn, event, x=None, **f):
    """RECORD ONLY - never read by the strategy. One row per decision (OPEN / CLOSE / SKIP) with its inputs and the
    two leg orders the decision implies. There is no LIVE order path for S5: these orders are descriptive."""
    try:
        conn.execute(PAPER_LOG)
        orders = None
        if f.get("qty") and f.get("side"):
            long_base = (f["side"] == "long") != (event == "CLOSE")          # closing reverses both legs
            orders = json.dumps([
                {"exchange": f["base_ex"], "coin": f["coin"], "side": "buy" if long_base else "sell",
                 "qty_coin": f["qty"], "ref_price": f.get("base_price"), "type": "taker (filled through book)"},
                {"exchange": f["other_ex"], "coin": f["coin"], "side": "sell" if long_base else "buy",
                 "qty_coin": f["qty"], "ref_price": f.get("other_price"), "type": "taker (filled through book)"}])
        cols = dict(ts=time.time(), event=event, orders=orders,
                    inputs=json.dumps({k: v for k, v in (x or {}).items()}, default=str), **f)
        conn.execute(f"INSERT INTO s5_paper_log ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     list(cols.values()))
    except Exception as e:                       # recording must never disturb the strategy
        log.warning("paper log failed: %s", e)


def run_cycle(conn, others):
    now = time.time()
    books = {"delta": delta_snapshot(requests.Session()), "binance": others.binance(), "bybit": others.bybit()}

    # ---- update open positions ----
    for p in conn.execute("SELECT * FROM xfund_positions WHERE status='open'").fetchall():
        base = p["base_ex"] or "delta"
        d, o = books[base].get(p["coin"]), books[p["other_ex"]].get(p["coin"])
        if not d or not o or min(d["bid"], d["ask"], o["bid"], o["ask"], d["mark"]) <= 0:
            others.missing[p["id"]] = others.missing.get(p["id"], 0) + 1
            if others.missing[p["id"]] >= 30:   # ~30 min without prices: delisted or halted
                conn.execute("UPDATE xfund_positions SET status='closed', closed_at=?, pnl_usd=mtm_pnl_usd, "
                             "close_reason='no market data for 30 min (delisted/halted?) - closed at last value' "
                             "WHERE id=?", (now, p["id"]))
                log.warning("%s closed: no market data for 30 min", p["coin"])
            continue
        others.missing.pop(p["id"], None)
        # accrue since this position's own last update (capped if the bot was paused)
        hours = min((now - (p["last_accrual_ts"] or p["opened_at"])) / 3600, 0.25)
        sign = 1 if p["delta_side"] == "long" else -1
        earn_h = sign * (o["rate_h"] - d["rate_h"])   # long base pays d, short other receives o
        funding = p["funding_usd"] + p["qty"] * d["mark"] * earn_h * hours
        dx, ox = leg_prices(p["delta_side"], d, o, closing=True)
        price_pnl = sign * p["qty"] * ((dx - p["delta_entry"]) - (ox - p["other_entry"]))
        exit_fees = p["qty"] * (dx * fee_rate(base) + ox * fee_rate(p["other_ex"]))
        mtm = price_pnl + funding - p["fees_usd"] - exit_fees
        leg_move = max(p["max_leg_move"], abs(d["mark"] / p["delta_entry"] - 1))
        low = p["low_count"] + 1 if earn_h * 8760 < CFG["exit_apr"] else 0
        if low >= CFG["exit_confirmations"]:
            conn.execute("UPDATE xfund_positions SET status='closed', closed_at=?, delta_exit=?, other_exit=?, "
                         "funding_usd=?, fees_usd=fees_usd+?, pnl_usd=?, mtm_pnl_usd=?, max_leg_move=?, "
                         "low_count=?, close_reason=?, last_accrual_ts=? WHERE id=?",
                         (now, dx, ox, funding, exit_fees, mtm, mtm, leg_move, low,
                          f"funding gap fell to {earn_h * 8760:.1%} APR", now, p["id"]))
            log.info("CLOSE %s %s-%s/%s pnl=$%.3f funding=$%.3f", p["coin"], p["delta_side"], base,
                     p["other_ex"], mtm, funding)
            paper_log(conn, "CLOSE", {"base": d, "other": o, "earn_h": earn_h}, position_id=p["id"], coin=p["coin"],
                      base_ex=base, other_ex=p["other_ex"], side=p["delta_side"], qty=p["qty"],
                      notional_usd=p["notional_usd"], base_price=dx, other_price=ox, fees_usd=exit_fees,
                      funding_usd=funding, pnl_usd=mtm, apr=earn_h * 8760,
                      reason=f"funding gap fell to {earn_h * 8760:.1%} APR")
        else:
            conn.execute("UPDATE xfund_positions SET funding_usd=?, mtm_pnl_usd=?, max_leg_move=?, low_count=?, "
                         "cur_apr=?, last_accrual_ts=? WHERE id=?",
                         (funding, mtm, leg_move, low, earn_h * 8760, now, p["id"]))
    conn.commit()

    # ---- scan opportunities ----
    opps, seen_now = [], set()
    notional = CFG["capital_usd"] / CFG["max_positions"]
    for base, ex in PAIRS:
        for coin, d in books[base].items():
            o = books[ex].get(coin)
            if not o or d["vol"] < min_volume(base) or o["vol"] < min_volume(ex):
                continue
            if min(d["bid"], d["ask"], o["bid"], o["ask"]) <= 0:
                continue
            if min(d["mark"], o["mark"]) <= 0 or abs(d["mark"] / o["mark"] - 1) > 0.02:   # different contract size / different token
                continue
            gap_h = o["rate_h"] - d["rate_h"]
            side = "long" if gap_h > 0 else "short"     # long the base leg when its rate is lower
            apr = abs(gap_h) * 8760
            de, oe = leg_prices(side, d, o)
            basis = (oe / de - 1) if side == "long" else (de / oe - 1)   # gained if prices converge
            costs = 2 * (fee_rate(base) + fee_rate(ex)) + \
                (d["ask"] - d["bid"]) / d["ask"] + (o["ask"] - o["bid"]) / o["ask"]
            edge = abs(gap_h) * CFG["expected_hold_hours"] + basis - costs
            key = (coin, base, ex, side)
            history = (others.streak.get(key, []) + [apr])[-CFG["confirm_scans"]:]
            seen_now.add(key)
            others.streak[key] = history
            opps.append({"coin": coin, "base_ex": base, "other_ex": ex, "delta_side": side, "apr": apr,
                         "edge": edge, "delta_rate_8h": d["rate_h"] * 8, "other_rate_8h": o["rate_h"] * 8,
                         "delta_vol": d["vol"], "de": de, "oe": oe,
                         "price_diff": abs(oe / de - 1), "basis": basis,
                         "confirmed_apr": min(history) if len(history) >= CFG["confirm_scans"] else 0.0,
                         "scans": len(history)})
    for key in [k for k in others.streak if k not in seen_now]:   # gap gone or side flipped -> restart
        del others.streak[key]
    opps.sort(key=lambda x: x["apr"], reverse=True)
    set_state(conn, "xfund_top", json.dumps([{k: v for k, v in x.items() if k not in ("de", "oe")}
                                             for x in opps[:12]]))

    held = {r["coin"] for r in conn.execute("SELECT coin FROM xfund_positions WHERE status='open'")}
    slots = CFG["max_positions"] - len(held)
    for x in sorted(opps, key=lambda x: x["confirmed_apr"], reverse=True):
        if slots <= 0:
            break
        # enter only if the gap held for confirm_scans scans in a row (judged by its LOWEST value),
        # the books can take the order, and the two prices agree
        if x["confirmed_apr"] < CFG["entry_apr"] or x["edge"] <= 0 or x["coin"] in held:
            continue
        if x["price_diff"] > CFG["max_price_diff"]:
            paper_log(conn, "SKIP", x, coin=x["coin"], base_ex=x["base_ex"], other_ex=x["other_ex"],
                      side=x["delta_side"], apr=x["confirmed_apr"], edge=x["edge"],
                      reason=f"price difference {x['price_diff']:.2%} > {CFG['max_price_diff']:.2%}")
            continue
        # fill $notional through the real order books: realistic entry prices, reject thin books
        try:
            bb, ba = book_levels(others.s, x["base_ex"], x["coin"], books[x["base_ex"]][x["coin"]])
            ob, oa = book_levels(others.s, x["other_ex"], x["coin"], books[x["other_ex"]][x["coin"]])
        except Exception as e:
            log.warning("order book %s failed: %s", x["coin"], e)
            continue
        long_base = x["delta_side"] == "long"
        de = fill_price(ba if long_base else bb, notional)
        oe = fill_price(ob if long_base else oa, notional)
        if not de or not oe:
            log.info("skip %s %s/%s: book too thin for $%.0f", x["coin"], x["base_ex"], x["other_ex"], notional)
            paper_log(conn, "SKIP", x, coin=x["coin"], base_ex=x["base_ex"], other_ex=x["other_ex"],
                      side=x["delta_side"], apr=x["confirmed_apr"], edge=x["edge"],
                      reason=f"book too thin for ${notional:.0f}")
            continue
        slippage = abs(de / x["de"] - 1) + abs(oe / x["oe"] - 1)
        basis = (oe / de - 1) if long_base else (de / oe - 1)
        if slippage > CFG["max_slippage"] or x["edge"] - x["basis"] + basis <= 0:
            log.info("skip %s %s/%s: slippage %.2f%%", x["coin"], x["base_ex"], x["other_ex"], slippage * 100)
            paper_log(conn, "SKIP", x, coin=x["coin"], base_ex=x["base_ex"], other_ex=x["other_ex"],
                      side=x["delta_side"], apr=x["confirmed_apr"], edge=x["edge"],
                      reason=f"slippage {slippage:.2%} or basis after fill", base_price=de, other_price=oe)
            continue
        x["de"], x["oe"], x["apr"] = de, oe, x["confirmed_apr"]
        slots -= 1
        qty = notional / x["de"]
        fees = qty * (x["de"] * fee_rate(x["base_ex"]) + x["oe"] * fee_rate(x["other_ex"]))
        conn.execute("INSERT INTO xfund_positions (coin, base_ex, other_ex, delta_side, opened_at, qty, "
                     "notional_usd, delta_entry, other_entry, entry_apr, cur_apr, fees_usd, last_accrual_ts, "
                     "status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'open')",
                     (x["coin"], x["base_ex"], x["other_ex"], x["delta_side"], now, qty, notional, x["de"],
                      x["oe"], x["apr"], x["apr"], fees, now))
        conn.commit()
        held.add(x["coin"])
        log.info("OPEN %s %s on %s / opposite on %s: gap %.1f%% APR (%s %.4f%%, %s %.4f%% per 8h)",
                 x["coin"], x["delta_side"], x["base_ex"], x["other_ex"], x["apr"] * 100, x["base_ex"],
                 x["delta_rate_8h"] * 100, x["other_ex"], x["other_rate_8h"] * 100)
        paper_log(conn, "OPEN", dict(x, slippage=slippage), coin=x["coin"], base_ex=x["base_ex"],
                  other_ex=x["other_ex"], side=x["delta_side"], qty=qty, notional_usd=notional, base_price=x["de"],
                  other_price=x["oe"], fees_usd=fees, apr=x["apr"], edge=x["edge"], reason="entry rules met",
                  position_id=conn.execute("SELECT MAX(id) FROM xfund_positions").fetchone()[0])
    conn.commit()
    return len(held), opps[0] if opps else None


def main():
    conn = db()
    others = Others()
    first = conn.execute("SELECT MIN(opened_at) FROM xfund_positions").fetchone()[0]
    mark_started(conn, "s5_delta_funding", first)
    log.info("Delta cross-exchange funding paper bot started")
    if CFG["mode"] != "PAPER":   # S5 has NO order-execution path: LIVE is refused, the strategy keeps paper trading
        log.error("S5_MODE=%s refused: S5 exchange order execution is not built - running PAPER", CFG["mode"])
    while True:
        try:
            n, best = run_cycle(conn, others)
            note = f"{n} open"
            if best:
                note += f", best gap {best['coin']} {best['base_ex']} vs {best['other_ex']} {best['apr']:.0%} APR"
            if CFG["mode"] != "PAPER":
                note += f" (S5_MODE={CFG['mode']} refused: PAPER only)"
            heartbeat(conn, "s5_delta_funding", note)
        except Exception as e:
            log.warning("cycle error: %s", e)
        time.sleep(CFG["poll_seconds"])


if __name__ == "__main__":
    from common import init_db
    init_db()
    main()
