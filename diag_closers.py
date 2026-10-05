"""Who closed the gaps? Read-only analysis of the transactions that closed Strategy 6 opportunities.

For each unique opportunity (best route per block/tx/pair) we fetch the CLOSING transaction's receipt from BSC and
look at which of our tracked pools it swapped on, in which direction, who sent it and which contract it called.

Classification (heuristic - labelled as inferred):
  ARBITRAGE-LIKE   : touched >= 2 tracked pools of the SAME token pair, buying on one and selling on the other,
                     and did not go through a known public router/aggregator
  AGGREGATOR/ROUTER: called a known public router / aggregator (normal user trade, possibly split across pools)
  SINGLE-POOL SWAP : touched only one tracked pool of the pair (an ordinary trade that moved the price back)
  OTHER            : anything else
"""
import os
import re
import time
from collections import Counter

os.environ["ARB_LOG"] = "diag"

from common import DATA, Rpc, db, topic  # noqa: E402
from config import BSC_RPC_CALLS, PAPER  # noqa: E402

SYNC = topic("Sync(uint112,uint112)")
V2SWAP = topic("Swap(address,uint256,uint256,uint256,uint256,address)")
UNI_SWAP = topic("Swap(address,address,int256,int256,uint160,uint128,int24)")
PCS_SWAP = topic("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)")
ROUTERS = {   # public routers / aggregators on BSC (to = these means a normal user-facing trade)
    "0x10ed43c718714eb63d5aa57b78b54704e256024e": "PancakeSwap v2 router",
    "0x13f4ea83d0bd40e75c8222255bc855a974568dd4": "PancakeSwap smart router",
    "0x1b81d678ffb9c0263b24a97847620c99d213eb14": "PancakeSwap v3 router",
    "0x1a0a18ac4becddbd6389559687d1a73d8927e416": "PancakeSwap universal router",
    "0xd9c500dff816a1da21a48a732d3498bf09dc9aeb": "PancakeSwap universal router 2",
    "0x111111125421ca6dc452d289314280a0f8842a65": "1inch v6",
    "0x1111111254eeb25477b68fb85ed929f73a960582": "1inch v5",
    "0x9333c74bdd1e118634fe5664aca7a9710b108bab": "OKX DEX router",
    "0x6131b5fae19ea4f9d964eac0408e4408b66337b5": "KyberSwap",
    "0xdef1c0ded9bec7f1a1670819833240f027b25eff": "0x exchange proxy",
    "0x4752ba5dbc23f44d87826276bf6fd6b1c372ad24": "Uniswap v2 router (BSC)",
    "0x5dc88340e1c5c6366864ee415d6034cadd1a9897": "Uniswap universal router (BSC)",
    "0xb971ef87ede563556b2ed4b1c0b0019111dd85d2": "Uniswap v3 router (BSC)",
}

rpc = Rpc(",".join(PAPER["fork_rpcs"]))
c = db()
import s4_dex as s4  # noqa: E402  (pool list)
pools = s4.Pools(Rpc(BSC_RPC_CALLS))
by_addr = {p["pair"].lower(): p for p in pools.pools}

rows = [dict(r) for r in c.execute("SELECT * FROM intra_opps")]
uniq = {}
for r in rows:
    k = (r["block"], r["tx_index"], r["route"].split(" ")[0])
    if k not in uniq or r["net_usd"] > uniq[k]["net_usd"]:
        uniq[k] = r
best = list(uniq.values())
print(f"unique opportunities: {len(best)}")


def direction(lg, p, base):
    """+1 if the swap BOUGHT `base` (base left the pool), -1 if it sold base into it, 0 unknown."""
    t = lg["topics"][0]
    words = [lg["data"][2 + 64 * k: 66 + 64 * k] for k in range((len(lg["data"]) - 2) // 64)]
    if t == V2SWAP and len(words) >= 4:
        a0in, a1in, a0out, a1out = (int(w, 16) for w in words[:4])
        out0, out1 = a0out > 0, a1out > 0
        base_is_0 = p["t0"] == base
        return 1 if (out0 if base_is_0 else out1) else -1
    if t in (UNI_SWAP, PCS_SWAP) and len(words) >= 2:
        a0 = int(words[0], 16)
        a0 = a0 - (1 << 256) if a0 >= 1 << 255 else a0
        base_is_0 = p["t0"] == base
        pool_got0 = a0 > 0          # positive = pool received token0
        return (-1 if pool_got0 else 1) if base_is_0 else (1 if pool_got0 else -1)
    return 0


cls, senders, targets, examples = Counter(), Counter(), Counter(), {}
same_sender_as_creator = 0
for r in best:
    if not r["closed_tx_hash"]:
        cls["NOT CLOSED IN REPLAY WINDOW"] += 1
        continue
    pair = tuple(sorted(r["route"].split(" ")[0].split("/")))
    try:
        rc = rpc.call("eth_getTransactionReceipt", [r["closed_tx_hash"]])
        tx = rpc.call("eth_getTransactionByHash", [r["closed_tx_hash"]])
        creator = rpc.call("eth_getTransactionByHash", [r["tx_hash"]])
    except Exception as e:
        cls["DATA UNAVAILABLE"] += 1
        continue
    base = pair[0] if pair[0] not in ("USDT", "WBNB") or pair[1] in ("USDT",) and pair[0] == "WBNB" else pair[1]
    y = r["route"].split("/")[0]
    touched = {}
    for lg in rc["logs"]:
        p = by_addr.get(lg["address"].lower())
        if p and tuple(sorted((p["t0"], p["t1"]))) == pair and lg["topics"][0] in (V2SWAP, UNI_SWAP, PCS_SWAP):
            touched.setdefault(lg["address"].lower(), set()).add(direction(lg, p, y))
    dirs = set().union(*touched.values()) if touched else set()
    to = (tx.get("to") or "").lower()
    frm = tx["from"].lower()
    same_sender_as_creator += frm == creator["from"].lower()
    if to in ROUTERS:
        k = f"AGGREGATOR/ROUTER ({ROUTERS[to]})"
    elif len(touched) >= 2 and {1, -1} <= dirs:
        k = "ARBITRAGE-LIKE (bought on one pool, sold on another, same tx)"
    elif len(touched) == 1:
        k = "SINGLE-POOL SWAP (one pool of the pair)"
    elif len(touched) >= 2:
        k = "MULTI-POOL SAME DIRECTION (split trade)"
    else:
        k = "OTHER (no swap on this pair's tracked pools)"
    cls[k] += 1
    senders[frm] += 1
    targets[to] += 1
    examples.setdefault(k, (r["route"], r["block"], r["tx_index"], r["closed_tx_index"], r["closed_tx_hash"],
                            frm, to, int(rc["gasUsed"], 16), int(tx["gasPrice"], 16) / 1e9))

print("\nWHO CLOSED THE GAP (closing transaction, inferred from its on-chain events):")
for k, n in cls.most_common():
    print(f"  {n:>3}  {k}")
print(f"\nclosing tx sent by the SAME address that created the gap: {same_sender_as_creator}")
print("most frequent closing senders:", [(a[:10] + '...', n) for a, n in senders.most_common(5)])
print("most frequent contracts called:", [(ROUTERS.get(a, a[:10] + '...'), n) for a, n in targets.most_common(5)])
print("\nexample per class (route, block, gap tx, closing tx index, closing hash, from, to, gasUsed, gasPrice gwei):")
for k, e in examples.items():
    print(f"  {k}\n     {e}")

# ---------------- detection latency from the engine's own log timestamps ----------------
print("\nDETECTION LATENCY (engine log time of each INTRA line vs that block's on-chain timestamp):")
lat, cache = [], {}
lines = [l for l in (DATA / "logs" / "s4_dex.log").read_text(encoding="utf-8", errors="replace").splitlines()
         if " INTRA " in l][-60:]
for l in lines:
    m = re.search(r"block (\d+) tx", l)
    if not m:
        continue
    b = int(m.group(1))
    logged = time.mktime(time.strptime(l[:19], "%Y-%m-%d %H:%M:%S")) - time.timezone + int(l[20:23]) / 1000
    if b not in cache:
        try:
            cache[b] = int(rpc.call("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
        except Exception:
            continue
    lat.append(logged - cache[b])
if lat:
    lat.sort()
    print(f"  n={len(lat)}  min {lat[0]:.1f}s  median {lat[len(lat) // 2]:.1f}s  90% {lat[int(len(lat) * 0.9)]:.1f}s  max {lat[-1]:.1f}s")
    print("  (log line is written when the replay window is recorded, i.e. the moment Strategy 6 reports it)")
