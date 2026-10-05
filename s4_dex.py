"""Strategies 4 + 6 - DEX-to-DEX arbitrage on BSC (paper), one event-replay engine.

Pools: v2 (PancakeSwap v2, BiSwap, ApeSwap) and v3 (PancakeSwap v3, Uniswap v3, every fee tier).

Every BSC block is replayed from the pools' own events, so nothing is sampled:
  - v2 pools emit Sync(reserve0, reserve1) after every swap        -> exact reserves
  - v3 pools emit Swap(..., sqrtPriceX96, liquidity, tick)          -> exact price state
  - v3 pools emit Mint/Burn(tickLower, tickUpper, amount)           -> exact liquidity map changes
Every window (~30 s) the state is re-read from the chain, so a missed event cannot drift.

v3 swaps are simulated exactly like the pool contract: liquidity is constant between active
price levels ("ticks"), and crossing a tick adds/removes that tick's liquidityNet. Each v3 pool's
ticks within +/- v3_profile_pct of the price are loaded from the chain and then kept up to date
from Mint/Burn events. A trade that would run past the loaded range is reported as unknown
(None), never guessed.

Two results come out of one replay:
  Strategy 4 - the state at the END of every block: gaps, profit by trade size, exact lifetimes.
  Strategy 6 - the state after EVERY TRANSACTION inside a block: gaps that appear after one swap
               and how many transactions later someone else closes them.
"""
import bisect
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode

from common import Rpc, RpcError, db, get_logger, heartbeat, mark_started, selector, topic
from config import BSC_RPC, BSC_RPC_CALLS, DEX as CFG, INTRA, USD_INR

log = get_logger("s4_dex")
GET_RESERVES = selector("getReserves()")
SLOT0 = selector("slot0()")
LIQUIDITY = selector("liquidity()")
TICK_BITMAP = selector("tickBitmap(int16)")
TICKS = selector("ticks(int24)")
ZERO = "0x" + "0" * 40
INF = float("inf")

SYNC = topic("Sync(uint112,uint112)")
UNI_SWAP = topic("Swap(address,address,int256,int256,uint160,uint128,int24)")
PCS_SWAP = topic("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)")
MINT = topic("Mint(address,address,int24,int24,uint128,uint256,uint256)")
BURN = topic("Burn(address,int24,int24,uint128,uint256,uint256)")


def signed(word):
    """Two's-complement int from a 32-byte hex word (int24 / int128 are sign-extended by the ABI)."""
    v = int(word, 16)
    return v - (1 << 256) if v >= 1 << 255 else v


signed24 = signed   # kept for older imports


def call_data(sig, types=(), args=()):
    return selector(sig) + (encode(list(types), list(args)).hex() if types else "")


# ======================================================================
# Swap maths
# ======================================================================

def amount_out(a_in, r_in, r_out, fee):
    """Uniswap-v2 constant product, fee taken from the input."""
    a = a_in * (1 - fee)
    return a * r_out / (r_in + a)


class TickMap:
    """Active ticks of one v3 pool in [lo, hi], with their liquidityNet."""

    def __init__(self, lo, hi, nets, block):
        self.lo, self.hi, self.block = lo, hi, block
        self.net = dict(nets)
        self.ticks = sorted(self.net)
        self.loaded_at = time.time()

    def add(self, tick, delta):
        if tick not in self.net:
            bisect.insort(self.ticks, tick)
            self.net[tick] = 0
        self.net[tick] += delta

    def below(self, tick):
        """Largest active tick <= tick inside the loaded range, else None."""
        i = bisect.bisect_right(self.ticks, tick) - 1
        return self.ticks[i] if i >= 0 and self.ticks[i] >= self.lo else None

    def above(self, tick):
        """Smallest active tick > tick inside the loaded range, else None."""
        i = bisect.bisect_right(self.ticks, tick)
        return self.ticks[i] if i < len(self.ticks) and self.ticks[i] <= self.hi else None


def v3_walk(sqrt_p, liq, tick, tm, zero_for_one, net_in):
    """Exact v3 swap of net_in raw units (fee already removed). Returns raw output,
    or None if the swap would run past the loaded tick range (unknown liquidity).
    With net_in=INF returns (None, capacity) where capacity = input that reaches the range edge."""
    out, used = 0.0, 0.0
    if not tm.lo <= tick <= tm.hi:   # price has moved outside the loaded map - liquidity unknown
        return None, 0.0
    while True:
        if net_in - used <= 0:
            return out, None
        nt = tm.below(tick) if zero_for_one else tm.above(tick)
        edge = nt if nt is not None else (tm.lo if zero_for_one else tm.hi)
        sp_t = 1.0001 ** (edge / 2)
        if zero_for_one:
            need = max(0.0, liq * (1 / sp_t - 1 / sqrt_p))
            if net_in - used <= need:
                new = 1 / (1 / sqrt_p + (net_in - used) / liq)
                return out + liq * (sqrt_p - new), None
            out += max(0.0, liq * (sqrt_p - sp_t))
        else:
            need = max(0.0, liq * (sp_t - sqrt_p))
            if net_in - used <= need:
                new = sqrt_p + (net_in - used) / liq
                return out + liq * (1 / sqrt_p - 1 / new), None
            out += max(0.0, liq * (1 / sqrt_p - 1 / sp_t))
        used += need
        sqrt_p = sp_t
        if nt is None:                # reached the edge of what we loaded
            return None, used
        if zero_for_one:
            liq -= tm.net[nt]
            tick = nt - 1
        else:
            liq += tm.net[nt]
            tick = nt
        if liq < 0:                   # inconsistent map - refuse to guess
            return None, used


# ======================================================================
# Pools
# ======================================================================

class Pools:
    def __init__(self, rpc):
        self.rpc = rpc
        tokens = {k: v.lower() for k, v in CFG["tokens"].items()}
        self.by_addr = {v: k for k, v in tokens.items()}
        self.dec = {k: rpc.call_fn(a, "decimals()", out_types=("uint8",))[0] for k, a in tokens.items()}
        pairs = sorted({frozenset((t, q)) for t in tokens for q in CFG["quotes"] if t != q}, key=sorted)
        self.pools = []  # dicts: kind, dex, pair, t0, t1, fee (+ spacing for v3)
        self.ticks = {}  # pool index -> TickMap (v3 only)
        self.batch_ok = None   # None = untested, True = node supports batching, False = it doesn't
        self.node_rpcs = [Rpc(u) for u in rpc.urls]          # one connection per node for parallel reads
        self.executor = ThreadPoolExecutor(len(self.node_rpcs))

        # ---- v2 pools ----
        for name, d in CFG["dexes"].items():
            probe = rpc.call_fn(d["factory"], "getPair(address,address)", ("address", "address"),
                                (tokens["WBNB"], tokens["USDT"]), ("address",))[0]
            if probe.lower() == ZERO:
                log.warning("%s factory check failed - DEX disabled", name)
                continue
            for pr in pairs:
                t, q = sorted(pr)
                pair = rpc.call_fn(d["factory"], "getPair(address,address)", ("address", "address"),
                                   (tokens[t], tokens[q]), ("address",))[0].lower()
                if pair == ZERO:
                    continue
                t0 = self.by_addr[rpc.call_fn(pair, "token0()", out_types=("address",))[0].lower()]
                fee = d["fee"]
                if name == "biswap":
                    try:  # BiSwap pools carry their own fee, in parts per 1000
                        fee = rpc.call_fn(pair, "swapFee()", out_types=("uint32",))[0] / 1000
                    except Exception:
                        log.warning("biswap %s/%s: fee read failed, using fallback %.4f", t, q, fee)
                self.pools.append({"kind": "v2", "dex": name, "pair": pair, "t0": t0,
                                   "t1": q if t0 == t else t, "fee": fee})

        # ---- v3 pools (all fee tiers), kept only if they hold enough money ----
        url = rpc.url
        v2_res = self.reserves(hex(int(rpc.call("eth_blockNumber", [], url=url), 16)), url)
        px = usd_prices(self, v2_res)
        candidates = []
        for name, d in CFG["v3"].items():
            for pr in pairs:
                t, q = sorted(pr)
                for fee in d["fees"]:
                    candidates.append((name, t, q, fee, ("eth_call", [{"to": d["factory"], "data": call_data(
                        "getPool(address,address,uint24)", ("address", "address", "uint24"),
                        (tokens[t], tokens[q], fee))}, "latest"])))
        found = rpc.batch([c[4] for c in candidates])
        kept = 0
        for (name, t, q, fee, _), res in zip(candidates, found):
            if not res or int(res, 16) == 0:
                continue
            pool = "0x" + res[-40:]
            try:
                t0 = self.by_addr[rpc.call_fn(pool, "token0()", out_types=("address",))[0].lower()]
                spacing = rpc.call_fn(pool, "tickSpacing()", out_types=("int24",))[0]
                tvl = sum(rpc.call_fn(tokens[tok], "balanceOf(address)", ("address",), (pool,))[0]
                          / 10 ** self.dec[tok] * px.get(tok, 0) for tok in (t, q))
            except Exception as e:
                log.warning("skip v3 pool %s %s/%s %s: %s", name, t, q, fee, e)
                continue
            if tvl < CFG["min_v3_tvl_usd"]:
                continue
            self.pools.append({"kind": "v3", "dex": f"{name}_{fee / 1e4:g}%", "pair": pool, "t0": t0,
                               "t1": q if t0 == t else t, "fee": fee / 1e6, "spacing": spacing})
            kept += 1
        log.info("tracking %d pools: %d v2 (%s) + %d v3 (%s)", len(self.pools), len(self.pools) - kept,
                 ", ".join(CFG["dexes"]), kept, ", ".join(CFG["v3"]))

    # ---- state ----
    def v2_state(self, p, r0, r1):
        return {"kind": "v2", "r": {p["t0"]: r0 / 10 ** self.dec[p["t0"]], p["t1"]: r1 / 10 ** self.dec[p["t1"]]}}

    @staticmethod
    def v3_state(p, sqrt_price_x96, tick, liq):
        if sqrt_price_x96 == 0:
            return None
        return {"kind": "v3", "sqrt": sqrt_price_x96 / 2 ** 96, "L": float(liq), "tick": tick}

    def name(self, i):
        p = self.pools[i]
        return f"{p['dex']} {p['t0']}/{p['t1']}"

    # ---- swaps ----
    def spot(self, i, st, tin):
        """Marginal price: units of the other token per unit of tin, before fees."""
        p = self.pools[i]
        tout = p["t1"] if tin == p["t0"] else p["t0"]
        if st["kind"] == "v2":
            return st["r"][tout] / st["r"][tin]
        price01 = st["sqrt"] ** 2 * 10 ** (self.dec[p["t0"]] - self.dec[p["t1"]])   # t1 per t0
        return price01 if tin == p["t0"] else 1 / price01

    def swap(self, i, st, tin, amount):
        """Output (token units) for `amount` of tin, or None if it runs past known liquidity."""
        p = self.pools[i]
        tout = p["t1"] if tin == p["t0"] else p["t0"]
        if amount <= 0:
            return 0.0
        if st["kind"] == "v2":
            return amount_out(amount, st["r"][tin], st["r"][tout], p["fee"])
        tm = self.ticks.get(i)
        if tm is None:
            return None
        net = amount * (1 - p["fee"]) * 10 ** self.dec[tin]
        out, _ = v3_walk(st["sqrt"], st["L"], st["tick"], tm, tin == p["t0"], net)
        return None if out is None else out / 10 ** self.dec[tout]

    def capacity(self, i, st, tin):
        """Largest input of tin we can price (v2: 30% of reserve, v3: up to the loaded tick range)."""
        p = self.pools[i]
        if st["kind"] == "v2":
            return st["r"][tin] * 0.3
        tm = self.ticks.get(i)
        if tm is None:
            return 0.0
        _, cap = v3_walk(st["sqrt"], st["L"], st["tick"], tm, tin == p["t0"], INF)
        return cap / 10 ** self.dec[tin] / (1 - p["fee"])

    def apply_liquidity_event(self, i, st, tick_lower, tick_upper, delta, block):
        """Mint (+) / Burn (-) of `delta` liquidity between two ticks, at `block`."""
        tm = self.ticks.get(i)
        if tm is not None and block > tm.block:   # events up to tm.block are already in the map
            tm.add(tick_lower, delta)
            tm.add(tick_upper, -delta)
        if st is not None and tick_lower <= st["tick"] < tick_upper:
            st["L"] += delta

    # ---- chain reads ----
    def clone(self):
        """Same pools, separate connections - for use from another thread."""
        c = object.__new__(Pools)
        c.__dict__.update(self.__dict__)
        c.rpc = Rpc(",".join(self.rpc.urls))
        c.node_rpcs = [Rpc(u) for u in self.rpc.urls]
        c.executor = ThreadPoolExecutor(len(c.node_rpcs))
        c.ticks = {}
        return c

    def parallel_batch(self, calls):
        """Split the batch across all nodes at once (one thread and one connection per node).
        Every call names an explicit block number, so all nodes read the same chain state."""
        size = Rpc.BATCH_LIMIT
        chunks = [calls[i:i + size] for i in range(0, len(calls), size)]
        per_node = [[] for _ in self.node_rpcs]
        for k, chunk in enumerate(chunks):
            per_node[k % len(self.node_rpcs)].append((k, chunk))
        results = [None] * len(chunks)

        def work(node, jobs):
            for k, chunk in jobs:
                results[k] = node._batch(chunk, node.urls[0])

        list(self.executor.map(work, self.node_rpcs, per_node))
        return [r for chunk_res in results for r in chunk_res]

    def read(self, calls, url):
        if self.batch_ok is not False:
            try:
                res = self.parallel_batch(calls) if self.batch_ok else self.rpc.batch(calls, url)
                self.batch_ok = True
                return res
            except Exception as e:
                if self.batch_ok:     # batching worked before: transient error, skip this read
                    raise
                log.info("batch RPC not available (%s) - using single calls", e)
                self.batch_ok = False
        res = []
        for m, params in calls:
            try:
                res.append(self.rpc.call(m, params, url=url))
            except Exception:
                res.append(None)
        return res

    def read_slow(self, calls):
        """Bulk reads (tick maps): one batch at a time across the nodes, backing off on rate limits.
        Calls name an explicit block, so any node returns the same data."""
        out, size = [], Rpc.BATCH_LIMIT
        for k in range(0, len(calls), size):
            chunk = calls[k:k + size]
            for attempt in range(6):
                node = self.node_rpcs[(k // size + attempt) % len(self.node_rpcs)]
                try:
                    res = node._batch(chunk, node.urls[0], retries=1)
                    break
                except Exception:
                    time.sleep(2 * (attempt + 1))
            else:
                raise RuntimeError("tick map read kept hitting rate limits")
            out += res
            time.sleep(0.15)
        return out

    def reserves(self, block_hex, url):
        """Per pool state (or None if its read failed), all at one block."""
        calls = []
        for p in self.pools:
            if p["kind"] == "v2":
                calls.append(("eth_call", [{"to": p["pair"], "data": GET_RESERVES}, block_hex]))
            else:
                calls.append(("eth_call", [{"to": p["pair"], "data": SLOT0}, block_hex]))
                calls.append(("eth_call", [{"to": p["pair"], "data": LIQUIDITY}, block_hex]))
        res = self.read(calls, url)
        out, i, failed = [], 0, []
        for k, p in enumerate(self.pools):
            if p["kind"] == "v2":
                r = res[i]
                i += 1
                if not r or len(r) < 130:
                    out.append(None)
                    failed.append(k)
                    continue
                r0, r1, _ = decode(["uint112", "uint112", "uint32"], bytes.fromhex(r[2:]))
                out.append(self.v2_state(p, r0, r1))
                continue
            s0, lq = res[i], res[i + 1]
            i += 2
            if not s0 or not lq or len(s0) < 130:
                out.append(None)
                failed.append(k)
                continue
            out.append(self.v3_state(p, int(s0[2:66], 16), signed(s0[66:130]), int(lq, 16)))
        if failed:   # M3: "could not read" must never look like "no gap"
            log.warning("block %d: %d pool read(s) failed: %s", int(block_hex, 16), len(failed),
                        ", ".join(self.name(k) for k in failed[:8]))
        if len(failed) > len(out) / 2:
            raise RuntimeError(f"only {len(out) - len(failed)}/{len(out)} pool reserves returned")
        return out

    def load_ticks(self, idxs, states, block_hex=None, url=None):
        """Load active ticks within +/- v3_profile_pct of the current price, one pool at a time.
        Free nodes keep old state for only ~128 blocks (~58 s), so each pool is read at the LATEST
        block and stamped with that block number; replayed Mint/Burn events up to that block are
        already inside the map and are not applied to it again."""
        pct = CFG["v3_profile_pct"] / 100
        span = int(math.log(1 + pct) / math.log(1.0001)) + 1
        total = 0
        for i in idxs:
            st, p = states[i], self.pools[i]
            if st is None:
                continue
            sp = p["spacing"]
            # one extra tick spacing each side, so wide-spacing pools (1% tier) are not right at the edge
            lo_c, hi_c = (st["tick"] - span) // sp - 1, (st["tick"] + span) // sp + 1
            words = list(range(lo_c >> 8, (hi_c >> 8) + 1))
            bitmaps = self.read_slow([("eth_call", [{"to": p["pair"], "data": TICK_BITMAP + encode(
                ["int16"], [w]).hex()}, "latest"]) for w in words])
            ticks = []
            for w, bm in zip(words, bitmaps):
                if bm is None:
                    raise RuntimeError(f"tick bitmap read failed for {self.name(i)}")
                bits = int(bm, 16)
                while bits:
                    b = (bits & -bits).bit_length() - 1
                    bits &= bits - 1
                    if lo_c <= w * 256 + b <= hi_c:
                        ticks.append((w * 256 + b) * sp)
            res = self.read_slow([("eth_call", [{"to": p["pair"], "data": TICKS + encode(
                ["int24"], [t]).hex()}, "latest"]) for t in ticks])
            if any(r is None for r in res):
                raise RuntimeError(f"tick read failed for {self.name(i)}")
            stamp = int(self.rpc.call("eth_blockNumber", []), 16)   # map reflects the chain up to here
            self.ticks[i] = TickMap(lo_c * sp, hi_c * sp, {t: signed(r[66:130]) for t, r in zip(ticks, res)},
                                    stamp)
            total += len(ticks)
        return total


def usd_prices(pools, states):
    px = {"USDT": 1.0, "USDC": 1.0}
    for p, st in zip(pools.pools, states):  # WBNB first
        if st and p["dex"] == "pancake_v2" and {p["t0"], p["t1"]} == {"WBNB", "USDT"}:
            px["WBNB"] = st["r"]["USDT"] / st["r"]["WBNB"]
    for p, st in zip(pools.pools, states):
        if not st or p["dex"] != "pancake_v2":
            continue
        for t, q in ((p["t0"], p["t1"]), (p["t1"], p["t0"])):
            if t not in px and q in px and st["r"][t] > 0:
                px[t] = st["r"][q] / st["r"][t] * px[q]
    return px


# ======================================================================
# Opportunity evaluation
# ======================================================================

SIZES_INR = CFG["sizes_inr"]


def route_profit(pools, ia, sa, ib, sb, x, y, amount):
    """Buy y with `amount` of x on pool A, sell the y on pool B. Profit in x, or None if unpriceable."""
    got_y = pools.swap(ia, sa, x, amount)
    if got_y is None:
        return None
    got_x = pools.swap(ib, sb, y, got_y)
    return None if got_x is None else got_x - amount


def best_arb(pools, ia, sa, ib, sb, x, y):
    """Best input and profit (in x) for the round trip; (0, 0) if no gap before gas."""
    pa, pb = pools.pools[ia], pools.pools[ib]
    if pools.spot(ia, sa, x) * (1 - pa["fee"]) * pools.spot(ib, sb, y) * (1 - pb["fee"]) <= 1:
        return 0.0, 0.0
    hi = pools.capacity(ia, sa, x)
    if hi <= 0:
        return 0.0, 0.0
    lo = 0.0
    f = lambda a: route_profit(pools, ia, sa, ib, sb, x, y, a)
    g = lambda a: (lambda v: -INF if v is None else v)(f(a))
    for _ in range(80):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if g(m1) < g(m2):
            lo = m1
        else:
            hi = m2
    best = (lo + hi) / 2
    v = f(best)
    return (best, v) if v is not None else (0.0, 0.0)


def groups_for(pools, states, px, only_pairs=None):
    """Pool indices grouped by token pair (pools without state are left out)."""
    groups = {}
    for i, (p, st) in enumerate(zip(pools.pools, states)):
        if not st:
            continue
        key = tuple(sorted((p["t0"], p["t1"])))
        if only_pairs is not None and key not in only_pairs:
            continue
        # v3 pools were filtered by real balance at startup
        if p["kind"] == "v3" or sum(st["r"][t] * px.get(t, 0) for t in key) >= CFG["min_pool_usd"]:
            groups.setdefault(key, []).append(i)
    return groups


def evaluate(pools, states, px, gas_usd, only_pairs=None):
    """Gaps before gas, per token pair. Returns {pair: [gap, ...]} for every pair that was evaluated."""
    out = {}
    for key, idxs in groups_for(pools, states, px, only_pairs).items():
        x = "USDT" if "USDT" in key else "WBNB"     # trade from the quote token
        y = key[1] if key[0] == x else key[0]
        x_usd = px.get(x, 0)
        gaps = out.setdefault(key, [])
        if not x_usd:
            continue
        for ia in idxs:
            for ib in idxs:
                if ia == ib:
                    continue
                sa, sb = states[ia], states[ib]
                inp, prof = best_arb(pools, ia, sa, ib, sb, x, y)
                if prof * x_usd < CFG["min_gross_usd"]:     # M2: dust is not an opportunity
                    continue
                sizes = {}
                for inr in SIZES_INR:   # fixed trade sizes: None = beyond the liquidity we can price
                    p_size = route_profit(pools, ia, sa, ib, sb, x, y, inr / USD_INR / x_usd)
                    sizes[inr] = None if p_size is None else p_size * x_usd - gas_usd
                mid = pools.swap(ia, sa, x, inp)                  # predicted leg-A output (y)
                pa, pb = pools.pools[ia], pools.pools[ib]
                gaps.append({"route": f"{y}/{x} buy@{pa['dex']} sell@{pb['dex']}",
                             "input_usd": inp * x_usd, "gross_usd": prof * x_usd,
                             "net_usd": prof * x_usd - gas_usd, "sizes": sizes,
                             # ---- execution interface (read by paper/executor.py) ----
                             "exec": {"ia": ia, "ib": ib, "x": x, "y": y, "amount_in": inp, "mid_out": mid,
                                      "amount_out": inp + prof, "x_usd": x_usd, "gas_usd": gas_usd,
                                      "bnb_usd": px.get("WBNB", 0),
                                      "fees_usd": (inp * pa["fee"] + (mid or 0) * pb["fee"]
                                                   * pools.spot(ib, sb, y)) * x_usd,
                                      "state_a": dict(sa), "state_b": dict(sb)}})
    return out


# ======================================================================
# Replay engine
# ======================================================================

ON_DETECT = None   # set by run_all.py to the paper executor's submit() when paper execution is on

_shared = {"pools": None}
_shared_lock = threading.Lock()


def shared_pools(rpc):
    """Discover pools once (slow) and hand each caller its own copy with separate connections."""
    with _shared_lock:
        if _shared["pools"] is None:
            _shared["pools"] = Pools(rpc)
        return _shared["pools"].clone()


def fetch_logs(rpc, addresses, frm, to, chunk):
    out, i = [], 0
    while i < len(addresses):
        part = addresses[i:i + chunk]
        try:
            out += rpc.call("eth_getLogs", [{"fromBlock": hex(frm), "toBlock": hex(to), "address": part,
                                             "topics": [[SYNC, UNI_SWAP, PCS_SWAP, MINT, BURN]]}])
            i += chunk
            time.sleep(0.25)   # stay under the free node's rate limit
        except RpcError as e:
            if "blocked" in str(e).lower() and chunk > 1:
                chunk = max(1, chunk // 2)
                continue
            raise
    return out, chunk


def apply_log(pools, i, lg, states):
    """Update one pool's state (and tick map) from one of its events."""
    p, t0 = pools.pools[i], lg["topics"][0]
    words = [lg["data"][2 + 64 * k: 2 + 64 * (k + 1)] for k in range((len(lg["data"]) - 2) // 64)]
    if t0 == SYNC and p["kind"] == "v2" and len(words) >= 2:
        states[i] = pools.v2_state(p, int(words[0], 16), int(words[1], 16))
    elif t0 in (UNI_SWAP, PCS_SWAP) and p["kind"] == "v3" and len(words) >= 5:
        states[i] = pools.v3_state(p, int(words[2], 16), signed(words[4]), int(words[3], 16))
    elif t0 in (MINT, BURN) and p["kind"] == "v3" and len(lg["topics"]) >= 4:
        amount = int(words[1] if t0 == MINT else words[0], 16)
        pools.apply_liquidity_event(i, states[i], signed(lg["topics"][2]), signed(lg["topics"][3]),
                                    amount if t0 == MINT else -amount, int(lg["blockNumber"], 16))


class Recorder:
    """Turns per-block / per-transaction gap sets into database rows (written in one short burst)."""

    def __init__(self, conn, on_detect=None):
        self.conn = conn
        self.on_detect = on_detect   # optional: paper executor (receives each new intra-block opportunity)
        self.rows = []
        self.gross_eps = {}   # route -> episode (gap >= min_gross at the END of consecutive blocks)
        self.net_eps = {}     # route -> episode (profitable after gas at the end of consecutive blocks)
        self.intra = {}       # route -> open intra-block opportunity

    # ---- strategy 4: end of every block ----
    def end_of_block(self, blk, now, gaps_by_pair, blind_pairs, gas_usd):
        gaps = [g for lst in gaps_by_pair.values() for g in lst]
        if gaps:   # one row per size: the best route in this block
            for inr in SIZES_INR:
                vals = [(g["sizes"][inr], g["route"]) for g in gaps if g["sizes"][inr] is not None]
                if vals:
                    net, route = max(vals)
                    self.rows.append(("INSERT INTO dex_sizes (block, ts, size_inr, route, net_usd) VALUES (?,?,?,?,?)",
                                      (blk, now, inr, route, net)))
        for eps, keep in ((self.gross_eps, lambda g: True), (self.net_eps, lambda g: g["net_usd"] > 0)):
            live = {g["route"]: g for g in gaps if keep(g)}
            for route, g in live.items():
                ep = eps.setdefault(route, {"first": blk, "first_ts": now, "best": g})
                ep["last"], ep["last_ts"] = blk, now
                if g["net_usd"] > ep["best"]["net_usd"]:
                    ep["best"], ep["gas"] = g, gas_usd
                ep.setdefault("gas", gas_usd)
            for route in [r for r in eps if r not in live]:
                pair = tuple(sorted(route.split(" ")[0].split("/")))
                self.close(eps, route, complete=pair not in blind_pairs)

    def close(self, eps, route, complete=True):
        ep = eps.pop(route)
        blocks = ep["last"] - ep["first"] + 1          # exact: the gap was present at the end of each
        g = ep["best"]
        if eps is self.gross_eps:
            self.rows.append(("INSERT INTO dex_gross_episodes (route, first_block, last_block, blocks_open, first_ts, "
                              "best_gross_usd, best_net_usd, complete) VALUES (?,?,?,?,?,?,?,?)",
                              (route, ep["first"], ep["last"], blocks, ep["first_ts"], g["gross_usd"],
                               g["net_usd"], int(complete))))
        else:
            self.rows.append(("INSERT INTO dex_episodes (route, first_block, last_block, blocks_open, first_ts, "
                              "last_ts, best_profit_usd, gas_usd, best_net_usd, best_input_usd) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (route, ep["first"], ep["last"], blocks, ep["first_ts"], ep["last_ts"],
                               g["gross_usd"], ep["gas"], g["net_usd"], g["input_usd"])))
            log.info("GAP closed %s: %d block(s), best net $%.4f", route, blocks, g["net_usd"])

    def close_all(self, complete):
        for eps in (self.gross_eps, self.net_eps):
            for route in list(eps):
                self.close(eps, route, complete)

    # ---- strategy 6: after every transaction ----
    def after_tx(self, blk, txi, tx_hash, gaps_by_pair):
        live = {g["route"]: g for lst in gaps_by_pair.values() for g in lst if g["net_usd"] > 0}
        evaluated = {pair for pair in gaps_by_pair}
        for route, g in live.items():
            o = self.intra.get(route)
            if o is None:
                self.intra[route] = {"block": blk, "tx": txi, "hash": tx_hash, "best": g}
                if self.on_detect is not None:
                    try:
                        self.on_detect({"block": blk, "tx_index": txi, "tx_hash": tx_hash, "gap": g,
                                        "detected_at": time.time()})
                    except Exception as e:   # the executor must never disturb detection
                        log.warning("paper executor hook failed: %s", e)
            elif g["net_usd"] > o["best"]["net_usd"]:
                o["best"] = g
        for route in [r for r in self.intra if r not in live
                      and tuple(sorted(r.split(" ")[0].split("/"))) in evaluated]:
            o = self.intra.pop(route)
            same = blk == o["block"]
            self.intra_row(o, blk, txi, tx_hash, txi - o["tx"] if same else None,
                           "closed same block" if same else "closed later block")

    def intra_row(self, o, cb, ctx, chash, txs_open, outcome):
        g = o["best"]
        self.rows.append(("INSERT INTO intra_opps (block, ts, tx_index, tx_hash, route, gross_usd, net_usd, input_usd, "
                          "sizes, closed_block, closed_tx_index, closed_tx_hash, txs_open, outcome) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (o["block"], time.time(), o["tx"], o["hash"], g["route"], g["gross_usd"], g["net_usd"],
                           g["input_usd"], json.dumps(g["sizes"]), cb, ctx, chash, txs_open, outcome)))
        log.info("INTRA %s block %d tx %d: net $%.3f (trade $%.0f) -> %s%s", g["route"], o["block"], o["tx"],
                 g["net_usd"], g["input_usd"], outcome, f" after {txs_open} txs" if txs_open is not None else "")

    def flush(self):
        for sql, args in self.rows:
            self.conn.execute(sql, args)
        self.conn.commit()
        self.rows = []


def refresh_ticks(pools, states, block_hex, url, force=False):
    """(Re)load tick maps that are missing, stale, or whose price drifted near the loaded edge."""
    margin = 0.25
    todo = []
    for i, (p, st) in enumerate(zip(pools.pools, states)):
        if p["kind"] != "v3" or st is None:
            continue
        tm = pools.ticks.get(i)
        if force or tm is None or time.time() - tm.loaded_at > CFG["v3_profile_max_age_s"]:
            todo.append(i)
            continue
        width = tm.hi - tm.lo
        if not (tm.lo + width * margin <= st["tick"] <= tm.hi - width * margin):
            todo.append(i)
    if todo:
        n = pools.load_ticks(todo, states)
        log.info("loaded tick maps for %d v3 pool(s) (%d active ticks read)", len(todo), n)


def main():
    conn = db()
    calls = Rpc(BSC_RPC_CALLS)
    logs_rpc = Rpc(BSC_RPC)
    pools = shared_pools(calls)
    index = {p["pair"].lower(): i for i, p in enumerate(pools.pools)}
    pair_of = [tuple(sorted((p["t0"], p["t1"]))) for p in pools.pools]
    addresses = list(index)
    chunk = INTRA["address_chunk"]
    rec = Recorder(conn, on_detect=ON_DETECT)
    mark_started(conn, "s4_dex")
    mark_started(conn, "s6_intrablock")
    log.info("replay engine started on %d pools", len(addresses))
    base_block, base_states = None, None
    skip_from, skip_reason = None, ""   # first block we could not replay, and why
    totals = {"blocks": 0, "txs": 0, "skipped": 0}
    while True:
        try:
            url = calls.url
            head = int(calls.call("eth_blockNumber", [], url=url), 16) - 3   # lagging nodes must have it
            if base_block is None:
                base_states = pools.reserves(hex(head), url)
                refresh_ticks(pools, base_states, hex(head), url, force=not pools.ticks)
                if skip_from is not None and head >= skip_from:   # blocks lost while recovering
                    conn.execute("INSERT INTO dex_coverage (from_block, to_block, status, note, ts) VALUES (?,?,?,?,?)",
                                 (skip_from, head, "skipped", skip_reason, time.time()))
                    conn.commit()
                    log.warning("blocks %d-%d could not be replayed (%s)", skip_from, head, skip_reason)
                skip_from = None
                base_block = head
                time.sleep(INTRA["window_seconds"])
                continue
            if head - base_block < 5:
                time.sleep(5)
                continue
            to = min(head, base_block + INTRA["max_window_blocks"])
            px = usd_prices(pools, base_states)
            if "WBNB" not in px:
                raise RuntimeError("WBNB/USDT reserves missing, cannot price gas")
            gas_gwei = int(calls.call("eth_gasPrice", [], url=url), 16) / 1e9
            gas_usd = CFG["gas_units"] * gas_gwei * 1e-9 * px["WBNB"]

            logs, chunk = fetch_logs(logs_rpc, addresses, base_block + 1, to, chunk)
            logs.sort(key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
            states = [dict(s) if s else None for s in base_states]
            blind = {pair_of[i] for i, s in enumerate(states) if s is None}   # pairs we cannot fully see
            current = evaluate(pools, states, px, gas_usd)                     # gaps as of base_block
            now = time.time()
            i, blk = 0, base_block + 1
            for blk in range(base_block + 1, to + 1):   # every block, including blocks with no events
                while i < len(logs) and int(logs[i]["blockNumber"], 16) == blk:
                    txi, tx_hash, touched = int(logs[i]["transactionIndex"], 16), logs[i]["transactionHash"], set()
                    # apply every event of this transaction, then evaluate (mid-transaction states are not tradable)
                    while i < len(logs) and int(logs[i]["blockNumber"], 16) == blk \
                            and int(logs[i]["transactionIndex"], 16) == txi:
                        k = index.get(logs[i]["address"].lower())
                        if k is not None and states[k] is not None:
                            apply_log(pools, k, logs[i], states)
                            touched.add(pair_of[k])
                        i += 1
                    totals["txs"] += 1
                    if touched:
                        fresh = evaluate(pools, states, px, gas_usd, touched)
                        current.update(fresh)
                        rec.after_tx(blk, txi, tx_hash, fresh)                 # strategy 6
                rec.end_of_block(blk, now, current, blind, gas_usd)            # strategy 4
                totals["blocks"] += 1
            rec.rows.append(("INSERT INTO dex_coverage (from_block, to_block, status, note, ts) VALUES (?,?,?,?,?)",
                             (base_block + 1, to, "ok", f"{len(blind)} pair(s) partly unreadable" if blind else "",
                              now)))
            rec.flush()

            base_states = pools.reserves(hex(to), url)   # re-sync with the chain
            refresh_ticks(pools, base_states, hex(to), url)
            base_block = to
            cov = conn.execute("SELECT COALESCE(SUM(CASE WHEN status='ok' THEN to_block - from_block + 1 END), 0), "
                               "COALESCE(SUM(to_block - from_block + 1), 0) FROM dex_coverage").fetchone()
            heartbeat(conn, "s4_dex", f"block {to}, replayed {totals['blocks']} blocks, "
                                      f"coverage {cov[0] / max(cov[1], 1):.1%}, open gaps {len(rec.gross_eps)}")
            n = conn.execute("SELECT COUNT(*) FROM intra_opps").fetchone()[0]
            heartbeat(conn, "s6_intrablock", f"block {to}, replayed {totals['txs']} txs, {n} profitable gaps seen")
        except Exception as e:
            log.warning("cycle error: %s", e)
            rec.rows = [r for r in rec.rows if not r[0].startswith("INSERT INTO dex_coverage")]
            rec.close_all(complete=False)
            for o in list(rec.intra.values()):
                rec.intra_row(o, None, None, None, None, "replay interrupted")
            rec.intra.clear()
            if base_block is not None and skip_from is None:   # coverage row is written on recovery
                skip_from, skip_reason = base_block + 1, str(e)[:120]
                totals["skipped"] += 1
            try:
                rec.flush()
            except Exception:
                rec.rows = []
            base_block = None   # re-sync from scratch
            time.sleep(10)
        time.sleep(INTRA["window_seconds"])


if __name__ == "__main__":
    from common import init_db
    init_db()
    main()
