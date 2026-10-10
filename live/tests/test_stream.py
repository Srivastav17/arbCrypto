"""Real-time detection tests against REAL BSC state (read-only; nothing is sent).

A synthetic pending bundle (as the BlockRazor stream delivers it: transactions with their event logs) moves one pool's
price; the Backrunner must price the backrun with the engine's own maths and leave the live state untouched.
The last test subscribes to a real WebSocket feed (BSC_WSS or the public node) to prove live pool tracking works.

Run:  python -m live.tests.test_stream
"""
import os
import sys
import time
import traceback

os.environ.setdefault("ARB_LOG", "live_tests")   # keep test output out of the production logs

from eth_abi import encode  # noqa: E402

import s4_dex as s4  # noqa: E402
from live import stream  # noqa: E402

WSS = os.environ.get("BSC_WSS", "wss://bsc-rpc.publicnode.com")
T = None


def pool(dex, a, b):
    for i, p in enumerate(T.pools.pools):
        if p["dex"] == dex and {p["t0"], p["t1"]} == {a, b}:
            return i, p
    raise AssertionError(f"{dex} {a}/{b} not tracked")


def bundle(logs, h="0x" + "cd" * 32):
    return {"chainID": "56", "hash": h, "txs": [{"hash": h, "logs": logs}],
            "nextBlockNumber": T.head + 1, "maxBlockNumber": T.head + 1,
            "proxyBidContract": "0x74Ce839c6aDff544139f27C1257D34944B794605",
            "refundAddress": "0x6c1bcf1b99d9f0819459dad661795802d232437e", "refundCfg": 10380050}


def sync_log(p, r0, r1):
    return {"address": p["pair"], "topics": [s4.SYNC], "data": "0x" + encode(["uint112", "uint112"], [r0, r1]).hex()}


def raw_reserves(p):
    """The tracker's own reserves for this pair, back in raw token units."""
    k = T.index[p["pair"].lower()]
    r, dec = T.states[k]["r"], T.pools.dec
    return round(r[p["t0"]] * 10 ** dec[p["t0"]]), round(r[p["t1"]] * 10 ** dec[p["t1"]])


def t1_pending_trade_creates_backrun():
    k, p = pool("pancake_v2", "WBNB", "USDT")
    r0, r1 = raw_reserves(p)
    before = [dict(s) if s else None for s in T.states]
    got = []
    br = stream.Backrunner(T, got.append, "https://jp-bscscutum.blockrazor.xyz")
    # someone sells ~2% of the pool's WBNB-side value: reserves move the way a real swap moves them
    big = sync_log(p, int(r0 * 1.02), int(r1 / 1.02))
    opps = br.on_bundle(bundle([big]))
    assert opps and got == opps, "a 2% price move on pancake_v2 should open a backrun"
    o = max(opps, key=lambda o: o["gap"]["net_usd"])
    assert "pancake_v2" in o["gap"]["route"], o["gap"]["route"]
    assert o["trigger"]["hash"] == "0x" + "cd" * 32 and o["trigger"]["refund_cfg"] == 10380050
    assert o["target_block"] == T.head + 1 and o["max_block"] == T.head + 1
    assert [dict(s) if s else None for s in T.states] == before, "live state was modified by a pending bundle"
    return (f"{len(opps)} opp(s); best {o['gap']['route']} net ${o['gap']['net_usd']:.2f} on "
            f"${o['gap']['input_usd']:,.0f}; live state untouched")


def t2_irrelevant_and_liquidity_bundles_ignored():
    br = stream.Backrunner(T, lambda o: None, "x")
    assert br.on_bundle(bundle([{"address": "0x" + "12" * 20, "topics": [s4.SYNC], "data": "0x"}])) == []
    k, p = pool("pancake_v3_0.05%", "WBNB", "USDT")
    mint = {"address": p["pair"], "topics": [s4.MINT, "0x" + "0" * 64, "0x" + "0" * 64, "0x" + "0" * 64],
            "data": "0x" + "0" * 256}
    assert br.on_bundle(bundle([mint])) == [] and br.stats["skipped_liquidity"] == 1
    return "bundle on other contracts -> nothing; bundle adding v3 liquidity -> skipped (tick maps protected)"


def t3_no_gap_no_opportunity():
    k, p = pool("pancake_v2", "WBNB", "USDT")
    r0, r1 = raw_reserves(p)
    got = []
    br = stream.Backrunner(T, got.append, "x")
    br.on_bundle(bundle([sync_log(p, r0, r1)]))                      # state unchanged
    worst = [o for o in got if o["gap"]["net_usd"] > 1.0]
    assert not worst, f"unchanged state produced a >$1 opportunity: {worst[0]['gap']['route']}"
    return f"unchanged reserves -> {len(got)} opp(s) (only gaps that already existed, none > $1)"


def t4_websocket_tracking():
    tr = stream.PoolTracker(WSS, rpc=T.rpc, resync_s=3600)
    tr.pools, tr.index, tr.pair_of = T.pools, T.index, T.pair_of        # reuse discovery
    import threading
    threading.Thread(target=tr.run, daemon=True).start()
    t0 = time.time()
    while time.time() - t0 < 45 and tr.events < 5:
        time.sleep(1)
    assert tr.events >= 5, f"only {tr.events} pool events in {time.time() - t0:.0f}s from {WSS}"
    return f"{tr.events} pool events applied in real time in {time.time() - t0:.0f}s (head {tr.head}) via {WSS}"


TESTS = [t1_pending_trade_creates_backrun, t2_irrelevant_and_liquidity_bundles_ignored, t3_no_gap_no_opportunity,
         t4_websocket_tracking]


def main():
    global T
    print("discovering pools + reading live state (mainnet reads only)...")
    T = stream.PoolTracker(WSS)
    T.resync()
    passed = 0
    for t in TESTS:
        t0 = time.time()
        try:
            detail = t()
            passed += 1
            print(f"PASS  {t.__name__:<44} {time.time() - t0:5.1f}s  {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<44} {time.time() - t0:5.1f}s  {e}")
            traceback.print_exc(limit=3)
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
