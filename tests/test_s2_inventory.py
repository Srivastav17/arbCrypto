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


def t8_wallet_closed_detection():
    from s2_cross import WithdrawFees
    f = WithdrawFees()
    f.binance = {"PORTAL": {"BSC": {"fee": 1, "out": False, "in": True}, "ETH": {"fee": 5, "out": False, "in": True}},
                 "USDT": {"BSC": {"fee": 0, "out": True, "in": True}}}
    assert f.wallet_issue("PORTALUSDT", "binance", "bybit") == "binance PORTAL withdrawals off"
    assert f.wallet_issue("PORTALUSDT", "bybit", "binance") == ""          # deposits to Binance are open
    assert f.wallet_issue("MAGICUSDT", "binance", "bybit") == ""           # no data -> unknown, never flagged
    f.bybit = {"USDT": {"BSC": {"fee": 0, "out": False, "in": True}}}      # Bybit side known (API key)
    assert f.wallet_issue("PORTALUSDT", "bybit", "binance") == "", "USDT only needs to be deposited on Bybit"
    f.bybit["USDT"]["BSC"]["in"] = False
    assert f.wallet_issue("PORTALUSDT", "bybit", "binance") == "bybit USDT deposits off"
    return "withdrawals/deposits off flagged; unknown coins and missing Bybit data are not flagged"


def t9_robustness_without_top_trades():
    import sqlite3
    from common import SCHEMA
    from s2_cross import robustness
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    for net, gross, flag in ((24.0, 0.047, ""), (8.0, 0.024, ""), (0.5, 0.004, ""), (0.5, 0.003, ""),
                             (3.0, 0.005, "repeat")):                       # flagged rows never count
        c.execute("INSERT INTO cross_opps (ts, symbol, net_profit_usd, gross_top, confirmed, flag) "
                  "VALUES (1, 'X', ?, ?, 1, ?)", (net, gross, flag))
    c.execute("INSERT INTO cross_rebalances (ts, symbol, moved_usd, cost_usd) VALUES (1, 'X', 1000, 2.0)")
    c.execute("INSERT INTO state VALUES ('cross_inventory_summary', ?)",
              ('{"XUSDT": {"rebal_pending": 0, "price_pnl": 0}, "YUSDT": {"rebal_pending": 0, "price_pnl": 0}}',))
    rb = robustness(c, days=2)
    assert abs(rb["net_ex_top"] - (1.0 - 2.0)) < 1e-9, rb                  # 33 - 32 - rebalancing 2
    assert abs(rb["top_share"] - 32 / 33) < 1e-9, rb
    assert rb["big_gaps"] == 2 and rb["big_gaps_per_day"] == 1.0, rb
    assert rb["capital"] == 2 * 4 * CROSS["inventory_usd_per_coin"], rb
    assert abs(rb["apr"] - 31.0 / rb["capital"] * 365 / 2) < 1e-9, rb
    assert robustness(c, days=0.5)["apr"] is None
    return f"net without top 2 ${rb['net_ex_top']:.2f}, top share {rb['top_share']:.0%}, APR {rb['apr']:.1%}"


def t10_undo_after_rebalance_never_negative():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    _, ex, _ = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[500])
    delta = led.apply_trade("XUSDT", "bybit", "binance", ex)
    led.rebalance("XUSDT", 1.0, StubFees(0.30), now=0)           # moves half of the extra USDT away
    led.undo("XUSDT", delta)                                     # the trade is later flagged 'persistent'
    st = led.s["XUSDT"]
    low = min(st["bal"][e][a] for e in inv.EXCH for a in ("coin", "usdt"))
    assert low >= 0, f"negative balance after undo: {st['bal']}"
    now_v, _ = led.portfolio("XUSDT", 1.0)
    assert abs(now_v - (2000 - 0.60)) < 0.01, now_v                # only the two rebalance fees are gone
    return f"lowest balance after undo {low:.2f} (was negative before the fix); total value {now_v:.2f}"


def t11_pending_cost_ignores_paid_transit():
    led = ledger(500)
    usdt, coin = led.available("XUSDT", "bybit", "binance")
    _, ex, _ = inv.choose_size(ASKS, BIDS, FEE, FEE, usdt, coin, sizes=[500])
    led.apply_trade("XUSDT", "bybit", "binance", ex)
    before = led.imbalance_share("XUSDT", 1.0)
    led.rebalance("XUSDT", 1.0, StubFees(0.30), now=0)
    after = led.imbalance_share("XUSDT", 1.0)                    # still in transit
    assert before > 0.4 and after < 0.01, (before, after)
    return f"imbalance {before:.2f} before rebalance -> {after:.3f} while in transit (fee not charged twice)"


def t12_network_aliases():
    from s2_cross import WithdrawFees, network
    assert network("ARBI") == network("ARBITRUM") == "ARBITRUM" and network("bep20") == "BSC"
    f = WithdrawFees()
    f.binance = {"X": {"ARBITRUM": {"fee": 0.1, "out": True, "in": True}, "ETH": {"fee": 5, "out": True, "in": True}}}
    f.bybit = {"X": {network("ARBI"): {"fee": 0.1, "out": True, "in": True}, "ETH": {"fee": 5, "out": True, "in": True}}}
    usd, how = f.transfer("X", "binance", "bybit", 1.0)
    assert "ARBITRUM" in how and usd == 0.1, (usd, how)
    return f"Bybit 'ARBI' matched to Binance 'ARBITRUM': cheapest route {how} ${usd}"


TESTS = [t1_500_inventory_caps_2000_opportunity, t2_2000_inventory_allows_2000, t3_insufficient_usdt,
         t4_no_double_spending, t5_rebalancing_moves_inventory, t6_pnl_from_executed_size,
         t7_portfolio_identity_with_price_move, t8_wallet_closed_detection, t9_robustness_without_top_trades,
         t10_undo_after_rebalance_never_negative, t11_pending_cost_ignores_paid_transit, t12_network_aliases]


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
