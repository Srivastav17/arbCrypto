"""FREE public-mempool path - deterministic tests, no network, nothing is sent.  Run:  python -m live.tests.test_free"""
import os
import sys
import traceback

os.environ.setdefault("ARB_LOG", "live_tests")

from eth_abi import encode  # noqa: E402
from eth_account import Account  # noqa: E402

import s4_dex as s4  # noqa: E402
from common import selector  # noqa: E402
from live import broadcast, builders, pending  # noqa: E402
from live.tests import test_live as tl  # noqa: E402

WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
USDT = "0x55d398326f99059ff775485246999027b3197955"
ETH = "0x2170ed0880ac9a755fd29b2688956bd959f933f8"
ROUTER = "0x10ed43c718714eb63d5aa57b78b54704e256024e"
ROUTER_CS = "0x10ED43C718714eb63d5aA57B78B54704E256024E"   # checksummed (signing needs it)


def call(sig, types, args):
    return selector(sig) + encode(types, args).hex()


def t1_decode_v2_router():
    d = call("swapExactTokensForTokens(uint256,uint256,address[],address,uint256)",
             ["uint256", "uint256", "address[]", "address", "uint256"], [10 ** 18, 1, [WBNB, USDT], WBNB, 9])
    s = pending.decode_swaps(ROUTER, d, 0, WBNB)
    assert s == [{"kind": "v2", "path": [WBNB, USDT], "amount": 10 ** 18, "exact_out": False}], s
    d = call("swapExactETHForTokens(uint256,address[],address,uint256)",
             ["uint256", "address[]", "address", "uint256"], [1, [WBNB, USDT, ETH], WBNB, 9])
    s = pending.decode_swaps(ROUTER, d, 5 * 10 ** 17, WBNB)
    assert s[0]["amount"] == 5 * 10 ** 17 and s[0]["path"] == [WBNB, USDT, ETH], s
    d = call("swapTokensForExactTokens(uint256,uint256,address[],address,uint256)",
             ["uint256", "uint256", "address[]", "address", "uint256"], [777, 10 ** 30, [USDT, WBNB], WBNB, 9])
    s = pending.decode_swaps(ROUTER, d, 0, WBNB)
    assert s[0]["exact_out"] and s[0]["amount"] == 777, s
    return "exact-in, ETH-in (amount = msg.value, 3-hop path), exact-out decoded"


def t2_decode_v3_and_multicall():
    single = call("exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))",
                  ["(address,address,uint24,address,uint256,uint256,uint160)"], [(USDT, WBNB, 500, WBNB, 123, 1, 0)])
    path = bytes.fromhex(USDT[2:]) + (100).to_bytes(3, "big") + bytes.fromhex(WBNB[2:]) + \
        (2500).to_bytes(3, "big") + bytes.fromhex(ETH[2:])
    multi = call("exactInput((bytes,address,uint256,uint256))", ["(bytes,address,uint256,uint256)"],
                 [(path, WBNB, 456, 1)])
    wrapped = call("multicall(uint256,bytes[])", ["uint256", "bytes[]"],
                   [9, [bytes.fromhex(single[2:]), bytes.fromhex(multi[2:])]])
    s = pending.decode_swaps(ROUTER, wrapped, 0, WBNB)
    assert s[0] == {"kind": "v3", "path": [USDT, WBNB], "fees": [500], "amount": 123, "exact_out": False}, s[0]
    assert s[1] == {"kind": "v3", "path": [USDT, WBNB, ETH], "fees": [100, 2500], "amount": 456,
                    "exact_out": False}, s[1]
    assert pending.decode_swaps(ROUTER, "0xdeadbeef" + "00" * 32, 0, WBNB) == []
    return "exactInputSingle + 2-hop exactInput inside multicall decoded; unknown call -> nothing"


def t3_raw_transaction_rebuilt():
    acct = Account.create()
    out = []
    for tx in ({"nonce": 7, "gasPrice": 10 ** 8, "gas": 210000, "to": ROUTER_CS, "value": 5, "data": "0x1234",
                "chainId": 56},
               {"type": 2, "nonce": 8, "maxFeePerGas": 2 * 10 ** 8, "maxPriorityFeePerGas": 10 ** 8, "gas": 210000,
                "to": ROUTER_CS, "value": 0, "data": "0xabcd", "chainId": 56, "accessList": []}):
        signed = acct.sign_transaction(tx)
        raw = "0x" + signed.raw_transaction.hex().removeprefix("0x")
        import rlp
        b = bytes.fromhex(raw[2:])
        fields = rlp.decode(b[1:]) if tx.get("type") == 2 else rlp.decode(b)
        v, r, s_ = (int.from_bytes(x, "big") for x in fields[-3:])       # v / yParity, r, s as the node reports
        j = {"hash": "0x" + signed.hash.hex().removeprefix("0x"), "type": hex(tx.get("type", 0)),
             "nonce": hex(tx["nonce"]), "gas": hex(tx["gas"]), "to": ROUTER, "value": hex(tx["value"]),
             "input": tx["data"], "v": hex(v), "r": hex(r), "s": hex(s_)}
        if tx.get("type") == 2:
            j.update(maxFeePerGas=hex(tx["maxFeePerGas"]), maxPriorityFeePerGas=hex(tx["maxPriorityFeePerGas"]),
                     yParity=hex(v), accessList=[])
        else:
            j["gasPrice"] = hex(tx["gasPrice"])
        assert pending.raw_from_fields(j) == raw, f"type {tx.get('type', 0)} rebuild differs"
        j["nonce"] = hex(tx["nonce"] + 1)
        assert pending.raw_from_fields(j) is None, "a wrong field must fail the hash check"
        out.append(j["type"])
    return f"legacy and EIP-1559 signed transactions rebuilt byte-exact; tampered fields rejected"


def t4_v3_state_matches_s6_walk():
    tm = s4.TickMap(-2000, 2000, {-600: 10 ** 18, 600: -10 ** 18, -1200: 5 * 10 ** 17, 1200: -5 * 10 ** 17}, 1)
    for zf in (True, False):
        for net in (10 ** 15, 10 ** 17, 6 * 10 ** 17):
            ref, _ = s4.v3_walk(1.0, 1.5e18, 0, tm, zf, net)
            got = pending.v3_walk_state(1.0, 1.5e18, 0, tm, zf, net)
            assert (ref is None) == (got is None), (zf, net)
            if ref is not None:
                assert abs(got[0] - ref) <= 1e-9 * max(ref, 1), (zf, net, got[0], ref)
                assert abs(got[2] - __import__("math").floor(__import__("math").log(got[1] ** 2, 1.0001))) == 0
    return "same output as s4_dex.v3_walk for 6 swaps (both directions, crossing ticks); final tick consistent"


def t5_free_builder_request():
    trig = {"hash": "0xaa", "source": "public", "txs": [{"hash": "0xaa", "raw": "0xf1"}]}
    b = builders.for_trigger(trig, [])
    assert isinstance(b, builders.BlockRazorFree) and b.url == "https://bsc.blockrazor.xyz"
    req = b.request(trig, "0xf2", 101)
    assert req["json"]["method"] == "eth_sendMevBundle" and req["json"]["params"][0] == {
        "txs": ["0xf1", "0xf2"], "revertingTxHashes": [], "maxBlockNumber": 101}, req
    assert "Authorization" not in req["headers"], "the free endpoint needs no credentials"
    try:
        b.post(req)
        raise AssertionError("post() without a LIVE permit was not refused")
    except broadcast.BroadcastRefused:
        pass
    try:
        b.request({"source": "public", "txs": [{"hash": "0xaa", "raw": None}]}, "0xf2", 101)
        raise AssertionError("bundle built without the trigger's signed transaction")
    except builders.BuilderError:
        pass
    return "free endpoint, raw bundle [their tx, our tx], no credentials; refused without permit; no raw -> no bundle"


def t6_executor_free_route_paper_vs_live():
    fb = tl.FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0xfree"})
    o = tl.opp(gross=4.0)
    o["trigger"] = {"hash": "0xaa", "source": "public", "txs": [{"hash": "0xaa", "raw": "0xf1"}]}
    real_endpoint = builders.FREE_ENDPOINT
    builders.FREE_ENDPOINT = fb.url                       # the fake stands in for bsc.blockrazor.xyz
    plans = {}
    try:
        now = __import__("time").time()
        for mode, enabled in (("PAPER", False), ("LIVE", True)):
            ex, conn, saved = tl.executor(mode, enabled)
            try:
                p = ex.plan(conn, dict(o), now)
                plans[mode] = (p, ex.dispatch(p))
            finally:
                tl.restore(saved)
        pp, lp = plans["PAPER"][0], plans["LIVE"][0]
        assert pp["builder"] == "blockrazor_free" and pp["bid_method"] == "gas price"
        bid_wei = int(min(pp["bid_usd"] / pp["bnb_usd"], tl.TRADING["max_bid_bnb"]) * 1e18)
        assert pp["gas_price_wei"] == max(int(0.1e9), bid_wei // tl.TRADING["bid_gas_units"]), pp["gas_price_wei"]
        assert all(pp[f] == lp[f] for f in pp if not f.startswith("_")) and pp["_request"] == lp["_request"]
        assert plans["PAPER"][1][1] == "would trade" and plans["LIVE"][1][1] == "sent"
        sent = {k: v for k, v in fb.got[0].items() if k != "_auth"}
        assert len(fb.got) == 1 and sent == pp["_request"]["json"], "LIVE sent something other than PAPER's plan"
        assert sent["params"][0]["txs"][0] == "0xf1" and sent["params"][0]["txs"][1] == pp["raw_tx"]
        return (f"free route: builder blockrazor_free, bid via gas price {pp['gas_price_wei'] / 1e9:.3f} gwei; "
                f"PAPER and LIVE plans identical; LIVE transmitted exactly PAPER's bundle [their tx, our tx]")
    finally:
        builders.FREE_ENDPOINT = real_endpoint
        fb.close()


def t7_still_open_at_ready():
    import time as _t
    ex, conn, saved = tl.executor("PAPER", True)
    try:
        out = []
        for recheck, receipt, expect in (((0.4, 100), None, True),        # same head, route still profitable
                                         ((None, 100), None, False),      # gap gone on the latest state
                                         ((0.4, 101), {"status": "0x1"}, False)):   # a block passed, trigger mined
            o = tl.opp()
            o.update(detected_at=_t.time() - 0.05, arrived_at=_t.time() - 0.08, detect_head=100,
                     _recheck=lambda r=recheck: r)
            o["trigger"]["txs"] = [{"hash": "0xtrig"}]
            ex.rpc = type("R", (), {"call": staticmethod(
                lambda m, prm, rc=receipt, **k: rc if m == "eth_getTransactionReceipt" else "0x7")})()
            p = ex.plan(conn, o, _t.time())
            ex.measure_ready(p, o)
            assert p["still_open_at_ready"] is expect, (recheck, receipt, p["still_open_at_ready"])
            assert p["ms_arrival_to_ready"] >= p["ms_detect_to_ready"] >= 0 and p["ms_arrival_to_detect"] >= 25
            out.append(p["still_open_at_ready"])
        return f"open / gap gone / trigger already mined -> {out}; arrival->detect->ready timings recorded"
    finally:
        tl.restore(saved)


def t8_public_deadline_and_warm_nonce():
    import time as _t
    from config import TRADING
    ex, conn, saved = tl.executor("PAPER", True)
    try:
        calls = []
        ex.rpc = type("R", (), {"call": staticmethod(lambda m, prm, **k: calls.append(m) or "0x7")})()
        ex.refresh_nonce()                                       # what the background thread does every second
        calls.clear()
        o = tl.opp()
        o["target_block"], o["max_block"] = 101, 100 + TRADING["public_deadline_blocks"]
        o["trigger"] = {"hash": "0xaa", "source": "public", "txs": [{"hash": "0xaa", "raw": "0xf1"}]}
        t0 = _t.time()
        p = ex.plan(conn, o, _t.time())
        ms = (_t.time() - t0) * 1000
        assert p["max_block"] == 101 + TRADING["public_deadline_blocks"] - 1, p["max_block"]
        assert p["_request"]["json"]["params"][0]["maxBlockNumber"] == p["max_block"]
        assert "eth_getTransactionCount" not in calls, "nonce fetched on the hot path"
        assert p["nonce"] == 7
        return (f"public trigger: bundle valid blocks 101..{p['max_block']}; nonce from the warm cache (no network "
                f"call); plan() took {ms:.1f} ms")
    finally:
        tl.restore(saved)


def t9_already_mined_trigger_not_applied_twice():
    """A pending notice that arrives after the tx was mined must not be applied on top of the state that already
    contains it (that would create a fake gap)."""
    import threading
    from live.stream import PoolTracker
    pair = "0x" + "11" * 20
    pools = type("P", (), {})()
    pools.pools = [{"dex": "pancake_v2", "t0": "USDT", "t1": "WBNB", "fee": 0.0025, "kind": "v2", "pair": pair}]
    pools.by_addr, pools.dec, pools.ticks = {WBNB: "WBNB", USDT: "USDT"}, {"WBNB": 18, "USDT": 18}, {}
    t = object.__new__(PoolTracker)
    t.pools, t.lock, t.head, t.listeners, t.mined, t.events = pools, threading.RLock(), 100, [], {}, 0
    t.index, t.states = {pair: 0}, [{"r": {"WBNB": 1000.0, "USDT": 600000.0}}]
    seen = []
    br = type("B", (), {"on_bundle": lambda self, b, ep=None: seen.append(b) or []})()
    pm = pending.PublicMempool(t, br, "")
    d = call("swapExactTokensForTokens(uint256,uint256,address[],address,uint256)",
             ["uint256", "uint256", "address[]", "address", "uint256"], [10 ** 18, 1, [WBNB, USDT], WBNB, 9])
    tx = {"hash": "0x" + "ab" * 32, "to": ROUTER, "input": d, "value": "0x0"}
    assert pm.on_pending(dict(tx))["touching"] and len(seen) == 1, "still pending -> priced"
    t.mined[tx["hash"]] = 101                         # what PoolTracker.on_log records when it applies the mined log
    f = pm.on_pending(dict(tx, hash=tx["hash"].upper().replace("0X", "0x")))
    assert not f["touching"] and len(seen) == 1 and pm.stats["already_mined"] == 1, (f, len(seen))
    return "pending -> priced; same tx already mined (its log applied) -> skipped, no second application"


TESTS = [t1_decode_v2_router, t2_decode_v3_and_multicall, t3_raw_transaction_rebuilt, t4_v3_state_matches_s6_walk,
         t5_free_builder_request, t6_executor_free_route_paper_vs_live, t7_still_open_at_ready,
         t8_public_deadline_and_warm_nonce, t9_already_mined_trigger_not_applied_twice]


def main():
    passed = 0
    for t in TESTS:
        try:
            detail = t()
            passed += 1
            print(f"PASS  {t.__name__:<40} {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<40} {e}")
            traceback.print_exc(limit=3)
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
