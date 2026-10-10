"""Pending-trade PAPER path, end to end, on local forks of REAL BSC state. Nothing is ever broadcast.

1. Fork A (127.0.0.1:8551): a real swap pushes a pool's price. Its event logs and its storage changes (Anvil
   prestateTracer, diff mode - the same shape as BlockRazor's ?state=true stream) become a pending "bundle".
2. Production code, unchanged: Backrunner.on_bundle() -> LiveExecutor.plan() (PAPER, fresh unfunded key, real
   mainnet nonce) -> dispatch() -> Simulator.simulate(), which forks again (fork B, 8549), applies the storage
   changes and executes the EXACT signed transaction.
3. The fork result must match the plan: succeeded, profit == planned profit.

Run on a machine with anvil:  python -m live.tests.test_pending_e2e
"""
import json
import os
import sys
import tempfile
import time

os.environ.setdefault("ARB_LOG", "live_tests")

from eth_abi import encode  # noqa: E402
from eth_account import Account  # noqa: E402

import s4_dex as s4  # noqa: E402
from common import Rpc, db, selector  # noqa: E402
from config import BSC_RPC_CALLS, DEX, PAPER, TRADING  # noqa: E402
from live import broadcast, stream  # noqa: E402
from live.executor import LiveExecutor  # noqa: E402
from live.simulate import Simulator, create_address  # noqa: E402
from paper import arb  # noqa: E402
from paper.fork import Fork  # noqa: E402

SWAPPER = json.loads((arb.pathlib.Path(arb.__file__).parent / "contracts" / "TestSwapper.json")
                     .read_text(encoding="utf-8"))
TOK = {k: v.lower() for k, v in DEX["tokens"].items()}


def main():
    TRADING.update(mode="PAPER", enabled=False, builder_bid_share=0.0, min_net_profit_usd=0.0,
                   max_trade_usd=10 ** 9, max_opportunity_age_s=600, builders=["blockrazor=https://jp-bscscutum.blockrazor.xyz"])
    assert not broadcast.live_allowed()[0]
    mainnet = Rpc(BSC_RPC_CALLS)
    print("discovering pools + live state (mainnet reads only)...")
    tracker = stream.PoolTracker("unused", rpc=mainnet)       # pool discovery is slow (about a minute) ...
    tracker.resync()                                            # first resync loads tick maps (~1 min) ...
    tracker.resync()                                            # ... second one is fast: state at a FRESH block
    head = tracker.head                                         # free nodes only keep ~128 blocks of state
    ia = next(i for i, p in enumerate(tracker.pools.pools)
              if p["dex"] == "pancake_v3_0.05%" and {p["t0"], p["t1"]} == {"WBNB", "USDT"})
    pa = tracker.pools.pools[ia]

    # ---- 1. a real price-moving swap on fork A -> logs + storage changes ----
    time.sleep(5)          # `head` came from another node; let the fork source catch up to it (lagging nodes)
    with Fork(block=head, port=8551) as fa:
        w = Account.create()
        fa.set_native(w.address, 10 ** 20)
        swapper = fa.send(w, None, SWAPPER["bytecode"], 3_000_000, 50_000_000)["contractAddress"]
        raw = 300 * 10 ** 18
        arb.fund_token(fa, TOK["WBNB"], swapper, raw)
        data = selector(f"swapOnce({arb.LEG},address,uint256)") + encode(
            [arb.LEG, "address", "uint256"], [arb.leg(pa), TOK["WBNB"], raw]).hex()
        rc = fa.send(w, swapper, data, 3_000_000, 50_000_000)
        assert int(rc["status"], 16) == 1, "price push failed"
        diff = fa.rpc("debug_traceTransaction", [rc["transactionHash"],
                                                 {"tracer": "prestateTracer", "tracerConfig": {"diffMode": True}}])
        state = {a: v["storage"] for a, v in diff["post"].items() if v.get("storage")}
        logs = [{"address": lg["address"], "topics": lg["topics"], "data": lg["data"]} for lg in rc["logs"]]
    bundle = {"hash": rc["transactionHash"], "txs": [{"hash": rc["transactionHash"], "logs": logs}],
              "nextBlockNumber": head + 1, "maxBlockNumber": head + 1, "state": state}
    print(f"pending bundle: 300 WBNB sold into {pa['dex']} at block {head}; {len(logs)} logs, "
          f"{sum(len(v) for v in state.values())} storage changes in {len(state)} contracts")

    # ---- 2. production path ----
    got = []
    stream.Backrunner(tracker, got.append, "https://jp-bscscutum.blockrazor.xyz").on_bundle(bundle)
    assert got, "Backrunner found no opportunity after a 300 WBNB swap"
    opp = max(got, key=lambda o: o["gap"]["net_usd"])
    tmp = tempfile.mkdtemp()
    from live.wallet import create, load_executor
    create(os.path.join(tmp, "k.json"), os.path.join(tmp, "k.pw"))
    ex = LiveExecutor()
    ex.rpc, ex.pools = mainnet, tracker.pools
    ex.wallet = load_executor(os.path.join(tmp, "k.json"), os.path.join(tmp, "k.pw"))
    TRADING["contract"] = create_address(ex.wallet.address, 0)
    ex.builders = __import__("live.builders", fromlist=["x"]).configured(TRADING["builders"], "")
    conn = db() if False else __import__("sqlite3").connect(":memory:")
    conn.row_factory = __import__("sqlite3").Row
    LiveExecutor.migrate(conn)
    p = ex.plan(conn, opp, time.time())
    how, status, _ = ex.dispatch(p)
    print(f"plan: {p['route']}  size {p['amount_in']:.6g} {p['token_in']}  expected profit "
          f"{p['expected_amount_out'] - p['amount_in']:.6g} {p['token_in']}  nonce {p['nonce']}  tx {p['tx_hash'][:14]}...")
    print(f"      builder request: {p['request']['json']['method']} -> {p['request']['url']} (target {p['trigger_hash'][:12]}...)")
    print(f"dispatch: {how}")
    assert p["source"] == "pending" and p["raw_tx"] and p["request"] and status != "sent"

    # ---- 3. execution check of the exact bytes, state rebuilt from the storage changes ----
    sim = Simulator(tracker.pools)
    real_call = sim.rpc.call
    sim.rpc.call = lambda m, prm, **k: hex(head) if m == "eth_blockNumber" else real_call(m, prm, **k)  # same block
    res = sim.simulate(p, opp)
    expect = p["expected_amount_out"] - p["amount_in"]
    print(f"fork execution: {res['status']}  gas {res.get('gas_used')}  profit {res.get('profit_tokens')} "
          f"(planned {expect:.10g})  net ${res.get('net_usd')}\n  notes: {res.get('reason')}")
    ok = res["status"] == "SUCCEEDED" and abs(res["profit_tokens"] - expect) <= 1e-6 * max(expect, 1)
    print("\nPASS" if ok else "\nFAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
