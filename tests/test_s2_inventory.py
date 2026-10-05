"""Strategy 2 inventory tests - deterministic, no network.  Run:  python -m tests.test_s2_inventory"""
import sys
import traceback

import s2_inventory as inv
from config import CROSS

FEE = 0.001
ASKS = [(1.00, 1_000_000)]          # buy exchange: coin at $1.00, deep book
BIDS = [(1.02, 1_000_000)]          # sell exchange: coin at $1.02  -> ~1.8% after fees


class StubFees:
    def __init__(self, usd=0.30):
        self.usd = usd

    def transfer(self, coin, src, dst, price):
        return self.usd, f"{src} {coin} (stub)"


def ledger(inventory=500):
    CROSS["inventory_usd_per_coin"] = inventory
    led = inv.Ledger()
    led.ensure("XUSDT", 1.0)
    return led


def t1_500_inventory_caps_2000_opportunity():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    req, ex, reason = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[100, 500, 2000])
    assert req["size"] == 2000, req
    assert ex["size"] <= 500 + 1e-9, ex
    assert reason.startswith("capped"), reason
    return f"requested ${req['size']:,.0f} (net ${req['net']:.2f}) -> executed ${ex['size']:,.2f} (net ${ex['net']:.2f})"


def t2_2000_inventory_allows_2000():
    led = ledger(2000)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    req, ex, reason = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[100, 500, 2000])
    assert ex["size"] == 2000 and reason == "", (ex, reason)
    return f"executed ${ex['size']:,.0f}, not capped"


def t3_insufficient_usdt():
    req, ex, reason = inv.choose_size(ASKS, BIDS, FEE, FEE, 5, 10_000, sizes=[100, 500, 2000], min_trade=10)
    assert ex is None and reason.startswith("rejected"), reason
    req, ex2, reason2 = inv.choose_size(ASKS, BIDS, FEE, FEE, 300, 10_000, sizes=[100, 500, 2000])
    assert abs(ex2["size"] - 300) < 1e-9 and reason2.startswith("capped"), (ex2, reason2)
    return f"$5 USDT -> rejected; $300 USDT -> capped to ${ex2['size']:.0f}"


def t4_no_double_spending():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    _, ex1, _ = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[100, 500, 2000])
    led.apply_trade("XUSDT", "bybit", "binance", ex1)
    usdt2, coin2 = led.available("XUSDT", "bybit", "binance")
    _, ex2, reason2 = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt2, coin2, sizes=[100, 500, 2000])
    assert coin2 < coin and ex2 is None and reason2.startswith("rejected"), (coin2, ex2, reason2)
    try:
        led.apply_trade("XUSDT", "bybit", "binance", ex1)        # spending the same inventory again
        raise AssertionError("second identical trade was accepted")
    except AssertionError as e:
        if "accepted" in str(e):
            raise
    return (f"1st trade ${ex1['size']:.0f} leaves {coin2:.4f} coin on the sell exchange -> 2nd trade rejected "
            f"('{reason2[:40]}...'); booking it anyway raises 'inventory overdrawn'")


def t5_rebalancing_moves_inventory():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    _, ex, _ = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[500])
    led.apply_trade("XUSDT", "bybit", "binance", ex)
    assert led.needs_rebalance("XUSDT", 1.0)
    before, _ = led.portfolio("XUSDT", 1.0)
    cost, moved, how = led.rebalance("XUSDT", 1.0, StubFees(0.30), now=0)
    st = led.s["XUSDT"]
    assert st["transit"] and not led.needs_rebalance("XUSDT", 1.0)          # no second rebalance while in transit
    usdt_t, coin_t = led.available("XUSDT", "bybit", "binance")
    assert coin_t < 1, "coin in transit must not be usable yet"
    led.settle(now=CROSS["rebalance_minutes"] * 60 + 1)
    b, y = st["bal"]["binance"]["coin"], st["bal"]["bybit"]["coin"]
    assert abs(b - y) < 1.0, (b, y)                                          # back to an even split (minus fee)
    after, _ = led.portfolio("XUSDT", 1.0)
    assert abs((before - after) - cost) < 1e-6, (before, after, cost)        # value lost = fees exactly
    return f"moved ${moved:.0f}, fees ${cost:.2f}; unusable while in transit; after arrival coin split {b:.1f}/{y:.1f}"


def t6_pnl_from_executed_size():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    req, ex, _ = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[100, 500, 2000])
    direct = inv.simulate(ASKS, BIDS, ex["size"], FEE, FEE)
    assert abs(ex["net"] - direct["net"]) < 1e-9
    before, _ = led.portfolio("XUSDT", 1.0)
    led.apply_trade("XUSDT", "bybit", "binance", ex)
    after, _ = led.portfolio("XUSDT", 1.0)
    assert abs((after - before) - ex["net"]) < 1e-9, (after - before, ex["net"])
    assert ex["net"] < req["net"]
    return f"net ${ex['net']:.4f} = simulate(executed size) = portfolio change; requested size would claim ${req['net']:.2f}"


def t7_portfolio_identity_with_price_move():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    _, ex, _ = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[500])
    led.apply_trade("XUSDT", "bybit", "binance", ex)
    cost, _, _ = led.rebalance("XUSDT", 1.0, StubFees(0.30), now=0)
    now_v, start_v = led.portfolio("XUSDT", 1.10)                           # coin price +10%
    price_pnl = now_v - start_v - ex["net"] + cost
    coin_total = 1000 - (0.30 / 1.0)                                        # coin fee paid in coin
    assert abs(price_pnl - coin_total * 0.10) < 0.05, price_pnl
    return f"trade ${ex['net']:.2f} - fees ${cost:.2f} + price P&L ${price_pnl:.2f} = portfolio P&L ${now_v - start_v:.2f}"


TESTS = [t1_500_inventory_caps_2000_opportunity, t2_2000_inventory_allows_2000, t3_insufficient_usdt,
         t4_no_double_spending, t5_rebalancing_moves_inventory, t6_pnl_from_executed_size,
         t7_portfolio_identity_with_price_move]


def main():
    saved = dict(CROSS)
    passed = 0
    for t in TESTS:
        try:
            detail = t()
            passed += 1
            print(f"PASS  {t.__name__:<42} {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<42} {e}")
            traceback.print_exc(limit=2)
        finally:
            CROSS.clear()
            CROSS.update(saved)
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
