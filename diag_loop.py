"""Verify the looping claim with REAL AMM execution on a local fork (no theory).

For the same gap, from the same pool state (fork snapshot), compare:
  A) one ArbExecutor trade of size X
  B) N sequential trades of size X/N, each executed against the pool state left by the previous one
     (sequential transactions with nothing in between = the pool states a loop inside one tx would see)
Reports total profit and total gas for both. Fork only, fake funds.
"""
import os
import sys

os.environ["ARB_LOG"] = "diag"

import s4_dex as s4  # noqa: E402
from common import Rpc  # noqa: E402
from config import BSC_RPC_CALLS  # noqa: E402
from paper import arb  # noqa: E402
from paper.tests import test_paper as T  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 25
T.POOLS = s4.Pools(Rpc(BSC_RPC_CALLS))
CASES = [("v2 -> v2", "pancake_v2", "biswap", 1000), ("v3 -> v3", "pancake_v3_0.05%", "uniswap_v3_0.05%", 300),
         ("v2 -> v3", "pancake_v2", "pancake_v3_0.01%", 1000)]
for label, da, db, push in CASES:
    env = T.Env()
    try:
        ia, ib = T.find(da, "WBNB", "USDT"), T.find(db, "WBNB", "USDT")
        inp, prof, mid = T.profitable_case(env, ia, ib, "USDT", "WBNB", push)
        snap = env.fork.rpc("evm_snapshot", [])
        one = env.execute(ia, ib, "USDT", "WBNB", inp, 0, 0)
        g1 = int(one["rc"]["gasUsed"], 16)
        env.fork.rpc("evm_revert", [snap])
        total, gas, done = 0.0, 0, 0
        for k in range(N):
            r = env.execute(ia, ib, "USDT", "WBNB", inp / N, 0, 0)
            if not r["ok"]:
                break
            total += r["delta"]
            gas += int(r["rc"]["gasUsed"], 16)
            done += 1
        bnb = 1 / env.p.spot(ia, env.states([ia])[ia], "USDT")   # USDT per WBNB
        print(f"{label}: gap needs ${inp:,.0f}.")
        print(f"   one trade of ${inp:,.0f}:          profit ${one['delta']:,.4f}  gas {g1:,} (${g1 * T.GAS_PRICE / 1e18 * bnb:.4f})")
        print(f"   {done} loops of ${inp / N:,.0f} each:   profit ${total:,.4f}  gas {gas:,} (${gas * T.GAS_PRICE / 1e18 * bnb:.4f})"
              f"  -> {total / one['delta']:.2%} of the one-trade profit")
    finally:
        env.close()
