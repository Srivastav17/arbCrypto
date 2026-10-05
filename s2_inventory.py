"""Strategy 2 inventory ledger and inventory-constrained trade sizing (paper only).

Each coin starts with `inventory_usd_per_coin` worth of the COIN and the same amount of USDT on EACH exchange.
Four balances per coin are tracked (coin + USDT on Binance and on Bybit). A trade:
  * spends USDT on the BUY exchange and receives coin there,
  * sells the same coin quantity on the SELL exchange and receives USDT there,
and can never be larger than the USDT available on the buy exchange or the coin available on the sell exchange.
Rebalancing moves coin and USDT back towards an even split; the moved amounts are IN TRANSIT (unusable) until they
arrive, and withdrawal fees are deducted from what is moved.
"""
import json
import time

from config import CROSS as CFG

EXCH = ("binance", "bybit")


def simulate(asks, bids, size_usd, fee_buy, fee_sell):
    """Spend size_usd buying through `asks`, sell the bought coins through `bids`.
    Returns dict(net, qty, proceeds) or None if a book is too thin. qty = coin received after the buy fee
    (= coin sold on the other exchange); proceeds = USDT received after the sell fee."""
    spend, qty = 0.0, 0.0
    for p, q in asks:
        take = min(q, (size_usd - spend) / p)
        spend += take * p
        qty += take
        if spend >= size_usd - 1e-9:
            break
    if spend < size_usd * 0.999:
        return None
    qty *= (1 - fee_buy)                     # buy fee paid in coin
    proceeds, left = 0.0, qty
    for p, q in bids:
        take = min(q, left)
        proceeds += take * p
        left -= take
        if left <= 1e-12:
            break
    if left > 1e-12:
        return None
    proceeds *= (1 - fee_sell)
    return {"net": proceeds - size_usd, "qty": qty, "proceeds": proceeds, "size": size_usd}


def choose_size(asks, bids, fee_buy, fee_sell, usdt_avail, coin_avail, sizes=None, min_trade=None):
    """Best trade that the inventory can actually fund.
    Returns (requested, executed, reason): requested = best result ignoring inventory (for reporting),
    executed = best result within inventory (None = rejected), reason = '' / 'capped: ...' / 'rejected: ...'."""
    sizes = sizes or CFG["trade_sizes_usd"]
    min_trade = CFG["min_trade_usd"] if min_trade is None else min_trade
    results = [r for r in (simulate(asks, bids, s, fee_buy, fee_sell) for s in sizes) if r]
    requested = max(results, key=lambda r: r["net"]) if results else None
    feasible = []
    for s in sizes:
        s_exec = min(s, usdt_avail)                                 # USDT on the buy exchange
        if s_exec < min_trade:
            continue
        r = simulate(asks, bids, s_exec, fee_buy, fee_sell)
        if r and r["qty"] > coin_avail:                             # coin on the sell exchange
            s_exec = s_exec * coin_avail / r["qty"] * 0.999
            r = simulate(asks, bids, s_exec, fee_buy, fee_sell) if s_exec >= min_trade else None
        if r and r["qty"] <= coin_avail + 1e-12 and r["size"] <= usdt_avail + 1e-9:
            feasible.append(r)
    executed = max(feasible, key=lambda r: r["net"]) if feasible else None
    if requested is None:
        return None, None, "rejected: book too thin"
    if executed is None:
        return requested, None, (f"rejected: inventory too small (USDT on buy exchange ${usdt_avail:,.2f}, "
                                 f"coin on sell exchange {coin_avail:.6g})")
    if executed["size"] < requested["size"] - 1e-6:
        return requested, executed, (f"capped: requested ${requested['size']:,.0f}, executable "
                                     f"${executed['size']:,.2f} (USDT avail ${usdt_avail:,.2f}, coin avail "
                                     f"{coin_avail:.6g})")
    return requested, executed, ""


class Ledger:
    """Per-coin balances. State is a plain dict so it can be saved as JSON and tested without a database."""

    def __init__(self, state=None):
        self.s = state or {}

    # ---- setup / persistence ----
    def ensure(self, sym, price):
        if sym not in self.s and price:
            inv = CFG["inventory_usd_per_coin"]
            self.s[sym] = {"p0": price, "bal": {e: {"coin": inv / price, "usdt": float(inv)} for e in EXCH},
                           "transit": []}
        return self.s.get(sym)

    def dumps(self):
        return json.dumps(self.s)

    # ---- availability ----
    def settle(self, now=None):
        """Credit transfers that have arrived."""
        now = time.time() if now is None else now
        for st in self.s.values():
            keep = []
            for t in st["transit"]:
                if t["arrive"] <= now:
                    st["bal"][t["ex"]][t["asset"]] += t["amount"]
                else:
                    keep.append(t)
            st["transit"] = keep

    def available(self, sym, buy_ex, sell_ex):
        st = self.s[sym]
        return st["bal"][buy_ex]["usdt"], st["bal"][sell_ex]["coin"]

    # ---- trades ----
    def apply_trade(self, sym, buy_ex, sell_ex, result):
        """Book an executed trade. Returns the balance deltas (stored so the trade can be undone)."""
        st = self.s[sym]
        delta = {buy_ex: {"usdt": -result["size"], "coin": result["qty"]},
                 sell_ex: {"coin": -result["qty"], "usdt": result["proceeds"]}}
        for ex, d in delta.items():
            for asset, v in d.items():
                st["bal"][ex][asset] += v
        assert st["bal"][buy_ex]["usdt"] >= -1e-6 and st["bal"][sell_ex]["coin"] >= -1e-9, "inventory overdrawn"
        return delta

    def undo(self, sym, delta):
        """Reverse a booked trade. If a rebalance already moved part of what the trade added, reversing it can
        leave one exchange short; the shortfall is covered from that asset's funds in transit to the exchange,
        then from the other exchange - totals are unchanged, only the split is corrected (no fee)."""
        st = self.s[sym]
        for ex, d in delta.items():
            for asset, v in d.items():
                st["bal"][ex][asset] -= v
        for ex in EXCH:
            for asset in ("coin", "usdt"):
                short = -st["bal"][ex][asset]
                if short <= 0:
                    continue
                for t in st["transit"]:
                    if short > 0 and t["ex"] == ex and t["asset"] == asset:
                        take = min(short, t["amount"])
                        t["amount"] -= take
                        short -= take
                st["transit"] = [t for t in st["transit"] if t["amount"] > 0]
                other = EXCH[1 - EXCH.index(ex)]
                st["bal"][other][asset] -= short
                st["bal"][ex][asset] = 0.0

    # ---- rebalancing ----
    def needs_rebalance(self, sym, price):
        st = self.s[sym]
        if st["transit"]:
            return False                                   # one rebalance at a time
        lim = CFG["inventory_usd_per_coin"] * CFG["rebalance_trigger"]
        return any(st["bal"][e]["coin"] * price < lim or st["bal"][e]["usdt"] < lim for e in EXCH)

    def rebalance(self, sym, price, fees, now=None):
        """Move coin and USDT back to an even split. Fees are deducted from the moved amounts; the rest is in
        transit until it arrives. Returns (cost_usd, moved_usd, description) or None if nothing to move."""
        now = time.time() if now is None else now
        st, coin = self.s[sym], sym[:-4]
        b, y = st["bal"]["binance"], st["bal"]["bybit"]
        cost, moved, parts = 0.0, 0.0, []
        for asset, unit_px in (("coin", price), ("usdt", 1.0)):
            hi, lo = ("binance", "bybit") if b[asset] > y[asset] else ("bybit", "binance")
            amount = (st["bal"][hi][asset] - st["bal"][lo][asset]) / 2
            if amount * unit_px < 1.0:                     # nothing meaningful to move
                continue
            fee_usd, how = fees.transfer(coin if asset == "coin" else "USDT", hi, lo, unit_px)
            fee_units = fee_usd / unit_px
            if fee_units >= amount:
                continue
            st["bal"][hi][asset] -= amount
            st["transit"].append({"ex": lo, "asset": asset, "amount": amount - fee_units,
                                  "arrive": now + CFG["rebalance_minutes"] * 60})
            cost += fee_usd
            moved += amount * unit_px
            parts.append(f"{how} ${fee_usd:.3f}")
        return (cost, moved, " + ".join(parts)) if parts else None

    # ---- valuation ----
    def portfolio(self, sym, price):
        """(value now, value at start) of this coin's inventory, including amounts in transit."""
        st = self.s[sym]
        coin = sum(st["bal"][e]["coin"] for e in EXCH) + sum(t["amount"] for t in st["transit"] if t["asset"] == "coin")
        usdt = sum(st["bal"][e]["usdt"] for e in EXCH) + sum(t["amount"] for t in st["transit"] if t["asset"] == "usdt")
        return coin * price + usdt, 4 * CFG["inventory_usd_per_coin"]

    def effective(self, sym):
        """Balances with funds in transit counted at their destination (they are already paid for)."""
        st = self.s[sym]
        out = {e: dict(st["bal"][e]) for e in EXCH}
        for t in st["transit"]:
            out[t["ex"]][t["asset"]] += t["amount"]
        return out

    def imbalance_share(self, sym, price):
        """How far the coin split is from even, 0..1 (1 = one side empty) - used for the pending cost.
        In-transit funds count at their destination, so a rebalance already paid is not charged again."""
        eff = self.effective(sym)
        b, y = eff["binance"]["coin"], eff["bybit"]["coin"]
        return min(1.0, abs(b - y) * price / (2 * CFG["inventory_usd_per_coin"]))
