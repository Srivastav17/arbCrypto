"""Independent check of the Strategy 4/6 engine against the exchanges' own on-chain quoters.

  1. Every pool, both directions, every trade size: engine swap output vs the real quote
     (v2 router getAmountsOut / v3 QuoterV2, which crosses ticks) at the SAME block.
  2. Replay check: replay N blocks of events from a base state, compare with a fresh chain read.
  3. Swap outputs after the replay (tests Mint/Burn tick-map maintenance).
Free nodes keep old state for only ~58 s, so quotes are sent in fast batches, a few pools per round.
Usage: python diag_validate_s4.py [replay_blocks]
"""
import os
import sys
import time

os.environ["ARB_LOG"] = "diag"          # keep diagnostic output out of the live strategy log

from eth_abi import decode, encode  # noqa: E402

import s4_dex as s4  # noqa: E402
from common import Rpc, selector  # noqa: E402
from config import BSC_RPC, BSC_RPC_CALLS, DEX as CFG, USD_INR  # noqa: E402

ROUTERS = {"pancake_v2": "0x10ED43C718714eb63d5aA57B78B54704E256024E",
           "biswap": "0x3a6d8cA21D1CF76F653A67577FA0D27453350dD8",
           "apeswap": "0xcF0feBd3f17CEf5b47b0cD257aCf6025c5BFf3b7"}
QUOTERS = {"pancake": "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
           "uniswap": "0x78D78E420Da98ad378D7799bE8f4AF69033EB077"}
TOK = {k: v.lower() for k, v in CFG["tokens"].items()}
Q_SIG = selector("quoteExactInputSingle((address,address,uint256,uint24,uint160))")
A_SIG = selector("getAmountsOut(uint256,address[])")

rpc = Rpc(BSC_RPC_CALLS)
url = rpc.urls[0]
pools = s4.Pools(rpc)


def quote_call(p, tin, tout, amount, block_hex):
    raw = int(amount * 10 ** pools.dec[tin])
    if p["kind"] == "v2":
        data = A_SIG + encode(["uint256", "address[]"], [raw, [TOK[tin], TOK[tout]]]).hex()
        return ("eth_call", [{"to": ROUTERS[p["dex"]], "data": data}, block_hex])
    data = Q_SIG + encode(["(address,address,uint256,uint24,uint160)"],
                          [(TOK[tin], TOK[tout], raw, round(p["fee"] * 1e6), 0)]).hex()
    return ("eth_call", [{"to": QUOTERS[p["dex"].split("_")[0]], "data": data}, block_hex])


def parse(p, tout, res):
    if res is None:
        return None, None
    if p["kind"] == "v2":
        return decode(["uint256[]"], bytes.fromhex(res[2:]))[0][-1] / 10 ** pools.dec[tout], None
    amt, _, ticks, _ = decode(["uint256", "uint160", "uint32", "uint256"], bytes.fromhex(res[2:]))
    return amt / 10 ** pools.dec[tout], ticks


class Tally:
    def __init__(self, label):
        self.label, self.worst, self.case = label, 0.0, ""
        self.checked = self.crossed = self.unknown = self.reverted = self.dust = 0

    def report(self):
        print(f"[{self.label}] {self.checked} quotes compared ({self.crossed} crossed v3 ticks), "
              f"{self.unknown} beyond loaded liquidity, {self.reverted} sizes the pool cannot fill, "
              f"{self.dust} sub-cent outputs ignored; "
              f"worst difference {self.worst:.6%}")
        if self.case:
            print(f"    worst case: {self.case}")


def compare(states, block_hex, px, idxs, tally):
    jobs, calls = [], []
    for i in idxs:
        p, st = pools.pools[i], states[i]
        if st is None:
            continue
        for tin in (p["t0"], p["t1"]):
            tout = p["t1"] if tin == p["t0"] else p["t0"]
            if not px.get(tin):
                continue
            for inr in CFG["sizes_inr"]:
                amt = inr / USD_INR / px[tin]
                jobs.append((i, tin, tout, inr, pools.swap(i, st, tin, amt)))
                calls.append(quote_call(p, tin, tout, amt, block_hex))
    results = rpc.batch(calls, url) if calls else []
    for (i, tin, tout, inr, model), res in zip(jobs, results):
        chain, ticks = parse(pools.pools[i], tout, res)
        if chain is None:
            tally.reverted += 1
            continue
        tally.checked += 1
        tally.crossed += bool(ticks)
        if model is None:
            tally.unknown += 1
            continue
        if chain * px.get(tout, 0) < 0.01:   # sub-cent outputs are dominated by integer rounding
            tally.dust += 1
            continue
        d = abs(model / chain - 1) if chain else 0.0
        if d > tally.worst:
            tally.worst = d
            tally.case = (f"{pools.name(i)} {tin}->{tout} Rs {inr:,}: model {model:.10g} chain {chain:.10g}"
                          + (f" (ticks crossed {ticks})" if ticks else ""))


# ---------- 1. every pool, at fresh blocks ----------
head = int(rpc.call("eth_blockNumber", [], url=url), 16) - 2
states = pools.reserves(hex(head), url)
v3 = [i for i, p in enumerate(pools.pools) if p["kind"] == "v3"]
t0 = time.time()
n_ticks = pools.load_ticks(v3, states)
print(f"loaded tick maps for {len(v3)} v3 pools ({n_ticks} active ticks) in {time.time() - t0:.0f}s")
t1 = Tally("all pools, fresh block per round")
for k in range(0, len(pools.pools), 6):
    blk = hex(int(rpc.call("eth_blockNumber", [], url=url), 16) - 2)
    states = pools.reserves(blk, url)
    compare(states, blk, s4.usd_prices(pools, states), range(k, min(k + 6, len(pools.pools))), t1)
t1.report()

# ---------- 2. replay check ----------
n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
base = int(rpc.call("eth_blockNumber", [], url=url), 16) - 2
states = pools.reserves(hex(base), url)
while int(rpc.call("eth_blockNumber", [], url=url), 16) - 2 < base + n:
    time.sleep(1)
to = base + n
index = {p["pair"].lower(): i for i, p in enumerate(pools.pools)}
logs, _ = s4.fetch_logs(Rpc(BSC_RPC), list(index), base + 1, to, 5)
logs.sort(key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
replayed = [dict(s) if s else None for s in states]
kinds = {}
for lg in logs:
    k = index.get(lg["address"].lower())
    if k is not None and replayed[k] is not None:
        s4.apply_log(pools, k, lg, replayed)
        kinds[lg["topics"][0]] = kinds.get(lg["topics"][0], 0) + 1
fresh = pools.reserves(hex(to), url)
names = {s4.SYNC: "Sync", s4.UNI_SWAP: "uni Swap", s4.PCS_SWAP: "pcs Swap", s4.MINT: "Mint", s4.BURN: "Burn"}
print(f"[replay] blocks {base + 1}-{to}: {len(logs)} events: "
      + ", ".join(f"{names.get(t, t[:10])} {c}" for t, c in kinds.items()))
bad = 0
for i, (a, b) in enumerate(zip(replayed, fresh)):
    if a is None or b is None:
        continue
    if a["kind"] == "v2":
        d, ok = max(abs(a["r"][t] / b["r"][t] - 1) for t in a["r"]), None
        ok = d < 1e-9
    else:
        d = max(abs(a["sqrt"] / b["sqrt"] - 1), abs(a["L"] / b["L"] - 1) if b["L"] else 0)
        ok = d < 1e-9 and a["tick"] == b["tick"]
    if not ok:
        bad += 1
        print(f"    MISMATCH {pools.name(i)}: diff {d:.3e}"
              + (f" tick {a['tick']} vs {b['tick']}" if a["kind"] == "v3" else ""))
print(f"[replay] {len(fresh) - bad}/{len(fresh)} pool states identical to a fresh chain read at block {to}")

# ---------- 3. swaps on the replayed state (v3 pools only, the tick maps) ----------
t3 = Tally(f"replayed state, block {to}")
for k in range(0, len(v3), 6):
    compare(replayed, hex(to), s4.usd_prices(pools, fresh), v3[k:k + 6], t3)
t3.report()

print("\nRESULT:", "PASS" if max(t1.worst, t3.worst) < 1e-6 and bad == 0 else "CHECK THE DIFFERENCES ABOVE")
