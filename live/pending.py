"""FREE pending-trade source: the BSC public mempool (free WebSocket node) instead of BlockRazor's paid private stream.

Free nodes give the pending transaction but not its effect (no logs, no debug_traceCall). So for each pending
PancakeSwap router swap this module:
  1. decodes the router call (v2 router, v3 SwapRouter, v3 SmartRouter, incl. multicall) into hops,
  2. applies the hops that touch OUR tracked pools with S6's own pool maths (s4_dex.amount_out / the same v3 walk),
  3. emits the resulting pool state as standard Sync / Swap event logs,
and hands that "bundle" to the UNCHANGED Backrunner -> LiveExecutor path (same plan, risk checks, dispatch, records).

NEW LOGIC (not S6): steps 1-3 predict what a pending swap will do. Their accuracy is measured, not assumed: when the
swap is mined, the pool's REAL post-swap state (its own Sync/Swap event) is compared with the prediction and stored
in the pending_accuracy table.

The swapper's signed transaction is rebuilt from the feed (hash-checked) so a backrun bundle [their tx, our tx] can be
sent to BlockRazor's FREE general endpoint (https://bsc.blockrazor.xyz, raw bundle without a target hash -
built in live/builders.py, sent only through live/broadcast.py).
"""
import json
import math
import os
import threading
import time

import requests
import rlp
import websocket
from eth_abi import decode, encode
from eth_utils import keccak

import s4_dex as s4
from common import db, get_logger, heartbeat, selector
from config import DEX, TRADING as CFG

log = get_logger("live_mempool")
FREE_BUILDER = "https://bsc.blockrazor.xyz"            # BlockRazor general RPC: free, no subscription
ROUTERS = {"0x10ed43c718714eb63d5aa57b78b54704e256024e": "pancake_v2_router",
           "0x13f4ea83d0bd40e75c8222255bc855a974568dd4": "pancake_smart_router",
           "0x1b81d678ffb9c0263b24a97847620c99d213eb14": "pancake_v3_router"}
V2_EXACT_IN = {   # selector -> (argument types, index of amountIn or None = msg.value, index of path)
    selector("swapExactTokensForTokens(uint256,uint256,address[],address,uint256)"): (
        ["uint256", "uint256", "address[]", "address", "uint256"], 0, 2),
    selector("swapExactTokensForTokensSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)"): (
        ["uint256", "uint256", "address[]", "address", "uint256"], 0, 2),
    selector("swapExactTokensForETH(uint256,uint256,address[],address,uint256)"): (
        ["uint256", "uint256", "address[]", "address", "uint256"], 0, 2),
    selector("swapExactTokensForETHSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)"): (
        ["uint256", "uint256", "address[]", "address", "uint256"], 0, 2),
    selector("swapExactETHForTokens(uint256,address[],address,uint256)"): (
        ["uint256", "address[]", "address", "uint256"], None, 1),
    selector("swapExactETHForTokensSupportingFeeOnTransferTokens(uint256,address[],address,uint256)"): (
        ["uint256", "address[]", "address", "uint256"], None, 1),
    selector("swapExactTokensForTokens(uint256,uint256,address[],address)"): (            # SmartRouter
        ["uint256", "uint256", "address[]", "address"], 0, 2),
}
V2_EXACT_OUT = {  # selector -> (argument types, index of amountOut, index of path)
    selector("swapTokensForExactTokens(uint256,uint256,address[],address,uint256)"): (
        ["uint256", "uint256", "address[]", "address", "uint256"], 0, 2),
    selector("swapTokensForExactETH(uint256,uint256,address[],address,uint256)"): (
        ["uint256", "uint256", "address[]", "address", "uint256"], 0, 2),
    selector("swapETHForExactTokens(uint256,address[],address,uint256)"): (
        ["uint256", "address[]", "address", "uint256"], 0, 1),
    selector("swapTokensForExactTokens(uint256,uint256,address[],address)"): (             # SmartRouter
        ["uint256", "uint256", "address[]", "address"], 0, 2),
}
V3_SINGLE = {     # exactInputSingle: (tokenIn, tokenOut, fee, ..., amountIn at index)
    selector("exactInputSingle((address,address,uint24,address,uint256,uint256,uint256,uint160))"): (
        "(address,address,uint24,address,uint256,uint256,uint256,uint160)", 5),
    selector("exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))"): (
        "(address,address,uint24,address,uint256,uint256,uint160)", 4),
}
V3_PATH = {       # exactInput: (path bytes, ..., amountIn at index)
    selector("exactInput((bytes,address,uint256,uint256,uint256))"): ("(bytes,address,uint256,uint256,uint256)", 3),
    selector("exactInput((bytes,address,uint256,uint256))"): ("(bytes,address,uint256,uint256)", 2),
}
MULTICALL = {selector("multicall(uint256,bytes[])"): ["uint256", "bytes[]"],
             selector("multicall(bytes[])"): ["bytes[]"],
             selector("multicall(bytes32,bytes[])"): ["bytes32", "bytes[]"]}

ACCURACY = """
CREATE TABLE IF NOT EXISTS pending_accuracy (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, tx_hash TEXT, pool TEXT, dex TEXT, predicted TEXT, actual TEXT,
    rel_error REAL, mined_block INTEGER
);
"""


# ------------------------------------------------------------------------------------------ decoding
def decode_swaps(to, data, value, wbnb):
    """Router call -> list of swaps: {"kind": "v2"|"v3", "path": [addr...], "fees": [v3 fee...], "amount": int,
    "exact_out": bool}. Unknown calls -> []."""
    sel, args = data[:10], bytes.fromhex(data[10:])
    if sel in MULTICALL:
        inner = decode(MULTICALL[sel], args)[-1]
        return [s for c in inner for s in decode_swaps(to, "0x" + c.hex(), 0, wbnb)]
    if sel in V2_EXACT_IN:
        types, ia, ip = V2_EXACT_IN[sel]
        a = decode(types, args)
        return [{"kind": "v2", "path": [x.lower() for x in a[ip]], "amount": a[ia] if ia is not None else value,
                 "exact_out": False}]
    if sel in V2_EXACT_OUT:
        types, io, ip = V2_EXACT_OUT[sel]
        a = decode(types, args)
        return [{"kind": "v2", "path": [x.lower() for x in a[ip]], "amount": a[io], "exact_out": True}]
    if sel in V3_SINGLE:
        typ, ia = V3_SINGLE[sel]
        p = decode([typ], args)[0]
        return [{"kind": "v3", "path": [p[0].lower(), p[1].lower()], "fees": [p[2]], "amount": p[ia],
                 "exact_out": False}]
    if sel in V3_PATH:
        typ, ia = V3_PATH[sel]
        p = decode([typ], args)[0]
        raw, path, fees = p[0], [], []
        path.append("0x" + raw[:20].hex())
        i = 20
        while i + 23 <= len(raw):
            fees.append(int.from_bytes(raw[i:i + 3], "big"))
            path.append("0x" + raw[i + 3:i + 23].hex())
            i += 23
        return [{"kind": "v3", "path": path, "fees": fees, "amount": p[ia], "exact_out": False}]
    return []


# ------------------------------------------------------------------------------------------ v3 final state
def v3_walk_state(sqrt_p, liq, tick, tm, zero_for_one, net_in):
    """The SAME walk as s4_dex.v3_walk (exact input), but also returning the pool's final state.
    Returns (out, sqrt, tick, liquidity) or None if it runs past the loaded tick range."""
    out, used = 0.0, 0.0
    if not tm.lo <= tick <= tm.hi:
        return None
    while True:
        nt = tm.below(tick) if zero_for_one else tm.above(tick)
        edge = nt if nt is not None else (tm.lo if zero_for_one else tm.hi)
        sp_t = 1.0001 ** (edge / 2)
        if zero_for_one:
            need = max(0.0, liq * (1 / sp_t - 1 / sqrt_p))
            if net_in - used <= need:
                new = 1 / (1 / sqrt_p + (net_in - used) / liq)
                return out + liq * (sqrt_p - new), new, math.floor(math.log(new ** 2, 1.0001)), liq
            out += max(0.0, liq * (sqrt_p - sp_t))
        else:
            need = max(0.0, liq * (sp_t - sqrt_p))
            if net_in - used <= need:
                new = sqrt_p + (net_in - used) / liq
                return out + liq * (1 / sqrt_p - 1 / new), new, math.floor(math.log(new ** 2, 1.0001)), liq
            out += max(0.0, liq * (1 / sqrt_p - 1 / sp_t))
        used += need
        sqrt_p = sp_t
        if nt is None:
            return None
        if zero_for_one:
            liq -= tm.net[nt]
            tick = nt - 1
        else:
            liq += tm.net[nt]
            tick = nt
        if liq < 0:
            return None


PCS_V2_FACTORY = "ca143ce32fe78f1f7019d7d551a6402fc5350c73"
PCS_V2_INIT = bytes.fromhex("00fb7f630766e6a796048ea87d01acd3068e8ff67d078148a3fa3f4a84f69bd5")


def v2_pair(a, b):
    """PancakeSwap v2 pair address (CREATE2), no RPC."""
    t0, t1 = sorted((a.lower(), b.lower()))
    salt = keccak(bytes.fromhex(t0[2:]) + bytes.fromhex(t1[2:]))
    return "0x" + keccak(b"\xff" + bytes.fromhex(PCS_V2_FACTORY) + salt + PCS_V2_INIT)[12:].hex()


# reads of pools we do not track: one fixed node (not the tracker's, so not its rate limit), connection kept warm
EXT_RPC = os.environ.get("EXT_RPC", "https://bsc-dataseed1.bnbchain.org")
V3_EXT_MAX_MOVE = 0.005   # untracked v3 hop: trust the single-range estimate only up to a 0.5% sqrt-price (~1% price) move
PCS_V3_DEPLOYER ="41ff9aa7e16b8b1a8a8dc4f0efacd93d02d071c9"
PCS_V3_INIT = bytes.fromhex("6ce8eb472fa82df5469c6ab6d485f17c3ad13c8cd7af59b3d4a8026c5ce0f7e2")


def v3_pool(a, b, fee):
    """PancakeSwap v3 pool address (CREATE2 by the pool deployer), no RPC."""
    t0, t1 = sorted((a.lower(), b.lower()))
    salt = keccak(encode(["address", "address", "uint24"], [t0, t1, fee]))
    return "0x" + keccak(b"\xff" + bytes.fromhex(PCS_V3_DEPLOYER) + salt + PCS_V3_INIT)[12:].hex()


def word(v):
    return (v % (1 << 256)).to_bytes(32, "big").hex()


class PendingSimulator:
    """Predicts the effect of a decoded swap on our tracked pools; returns synthetic Sync/Swap logs."""

    def __init__(self, tracker):
        self.t = tracker
        p = tracker.pools
        self.sym = p.by_addr                                       # address -> symbol (tracked tokens only)
        self.v2 = {frozenset((x["t0"], x["t1"])): i for i, x in enumerate(p.pools) if x["dex"] == "pancake_v2"}
        self.v3 = {(frozenset((x["t0"], x["t1"])), round(x["fee"] * 1e6)): i
                   for i, x in enumerate(p.pools) if x["dex"].startswith("pancake_v3")}
        self.ext, self.ext_lock, self.ext_s = {}, threading.Lock(), requests.Session()   # pairs we do not track
        self.ext_warm = False

    def logs_for(self, swaps, states):
        """Apply every swap to `states` (a copy) and return (logs, predicted) for the pools it moved."""
        pools, dec, logs, predicted = self.t.pools, self.t.pools.dec, [], {}
        for sw in swaps:
            hops = list(zip(sw["path"][:-1], sw["path"][1:], sw.get("fees") or [None] * (len(sw["path"]) - 1)))
            if sw["exact_out"]:
                hops = self.exact_out_inputs(hops, sw["amount"], states)
            else:
                amt, out = sw["amount"], []
                for j, (a, b, fee) in enumerate(hops):
                    out.append((a, b, fee, amt))
                    nxt = self.hop(a, b, fee, amt, states, dry=True)
                    kind = sw["kind"]
                    if nxt is None and self.pool_of(a, b, fee, kind) is None \
                            and any(self.pool_of(x, y, f, kind) is not None for x, y, f in hops[j + 1:]):
                        # e.g. TOKEN -> BTCB (pool not ours) -> USDT (ours)
                        nxt = self.ext_hop(a, b, amt) if kind == "v2" else self.ext_hop_v3(a, b, fee, amt)
                    amt = nxt
                    if amt is None:
                        break
                hops = out
            for a, b, fee, amt_in in hops:
                if amt_in is None:
                    break
                k = self.pool_of(a, b, fee, sw["kind"])
                if k is None or states[k] is None:
                    continue
                if self.hop(a, b, fee, amt_in, states, dry=False) is None:
                    break
                st, p = states[k], pools.pools[k]
                if p["kind"] == "v2":
                    r0, r1 = (round(st["r"][p["t0"]] * 10 ** dec[p["t0"]]), round(st["r"][p["t1"]] * 10 ** dec[p["t1"]]))
                    logs.append({"address": p["pair"], "topics": [s4.SYNC], "data": "0x" + word(r0) + word(r1)})
                    predicted[k] = {"r0": r0, "r1": r1}
                else:
                    sq = int(st["sqrt"] * 2 ** 96)
                    logs.append({"address": p["pair"], "topics": [s4.UNI_SWAP, "0x" + "0" * 64, "0x" + "0" * 64],
                                 "data": "0x" + word(0) + word(0) + word(sq) + word(int(st["L"])) + word(st["tick"])})
                    predicted[k] = {"sqrt": sq, "tick": st["tick"], "L": int(st["L"])}
        return logs, predicted

    def ext_hop(self, a, b, amt_in):
        """Output (raw) of a PancakeSwap v2 hop through a pair we do NOT track, so a multi-hop swap's amount reaching
        our pool is known. Reserves read once per pair per ~block (cached 3 s); None if unknown or unreadable.
        Fee-on-transfer tokens make this an over-estimate - the fork checks use the real transaction."""
        pair = v2_pair(a, b)
        r = self.ext_read(pair, [(pair, "0x0902f1ac")])                                  # getReserves()
        if r is None or len(r[0]) < 130:
            return None
        r0, r1 = int(r[0][2:66], 16), int(r[0][66:130], 16)
        rin, rout = (r0, r1) if a < b else (r1, r0)            # token0 = lower address
        if rin == 0 or rout == 0:
            return None
        x = amt_in * 9975
        return x * rout // (rin * 10000 + x)                   # PancakeSwap v2 (0.25%)

    def ext_read(self, key, calls):
        """eth_call results (hex) for [(to, data)], cached 3 s under `key`; None if any call fails."""
        now = time.time()
        hit = self.ext.get(key)
        if hit is None or now - hit[0] > 3:
            try:
                with self.ext_lock:
                    if not self.ext_warm:
                        self.ext_warm = True
                        threading.Thread(target=self.keep_warm, daemon=True, name="ext_rpc_warm").start()
                    res = self.ext_s.post(EXT_RPC, timeout=2, json=[
                        {"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": to, "data": d}, "latest"]}
                        for i, (to, d) in enumerate(calls)]).json()
                out = [r.get("result") for r in sorted(res, key=lambda r: r["id"])]
            except Exception:
                return None
            if len(out) != len(calls) or any(not r or len(r) < 66 for r in out):
                return None                                    # no such pool
            hit = (now, out)
            self.ext[key] = hit
            if len(self.ext) > 2000:
                self.ext.clear()
        return hit[1]

    def keep_warm(self, every_s=15):
        """A cold HTTPS connection costs ~200 ms of handshakes; one cheap call every 15 s keeps it open (~75 ms/read)."""
        while True:
            time.sleep(every_s)
            try:
                with self.ext_lock:
                    self.ext_s.post(EXT_RPC, timeout=2, json={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber",
                                                              "params": []})
            except Exception:
                pass

    def ext_hop_v3(self, a, b, fee, amt_in):
        """Output (raw) of a PancakeSwap v3 hop through a pool we do NOT track: current price and in-range liquidity
        only (no tick crossing - fine for the small hops seen in multi-hop swaps; large ones are over-estimated,
        the fork checks use the real transaction). None if unknown."""
        pool = v3_pool(a, b, fee)
        r = self.ext_read(pool, [(pool, "0x3850c7bd"), (pool, "0x1a686502")])           # slot0(), liquidity()
        if r is None:
            return None
        sqrt_p, liq = int(r[0][2:66], 16) / 2 ** 96, int(r[1][2:66], 16)
        if sqrt_p == 0 or liq == 0:
            return None
        x = amt_in * (1 - fee / 1e6)
        new = liq * sqrt_p / (liq + x * sqrt_p) if a < b else sqrt_p + x / liq    # token0 in: price falls
        if abs(new / sqrt_p - 1) > V3_EXT_MAX_MOVE:
            return None                    # would likely cross ticks: an estimate without the tick map is not trusted
        return int(liq * (sqrt_p - new)) if a < b else int(liq * (1 / sqrt_p - 1 / new))

    def pool_of(self, a, b, fee, kind):
        sa, sb = self.sym.get(a), self.sym.get(b)
        if not sa or not sb:
            return None
        key = frozenset((sa, sb))
        return self.v2.get(key) if kind == "v2" else self.v3.get((key, fee))

    def hop(self, a, b, fee, amt_in, states, dry):
        """Output (raw) of one hop through OUR pool; updates states[k] unless dry. None = unknown pool/liquidity."""
        k = self.pool_of(a, b, fee, "v2" if fee is None else "v3")
        if k is None or states[k] is None:
            return None
        pools, p, st = self.t.pools, self.t.pools.pools[k], states[k]
        tin, tout = self.sym[a], self.sym[b]
        dec = pools.dec
        if p["kind"] == "v2":
            x = amt_in / 10 ** dec[tin]
            y = s4.amount_out(x, st["r"][tin], st["r"][tout], p["fee"])
            if not dry:
                st["r"][tin] += x
                st["r"][tout] -= y
            return int(y * 10 ** dec[tout])
        tm = pools.ticks.get(k)
        if tm is None:
            return None
        res = v3_walk_state(st["sqrt"], st["L"], st["tick"], tm, tin == p["t0"], amt_in * (1 - p["fee"]))
        if res is None:
            return None
        out, sq, tick, liq = res
        if not dry:
            st.update(sqrt=sq, tick=tick, L=liq)
        return int(out)

    def exact_out_inputs(self, hops, amount_out, states):
        """v2 exact-output: walk back from the end; each hop's input only where the pool is ours."""
        res, need = [], amount_out
        for a, b, fee in reversed(hops):
            k = self.pool_of(a, b, fee, "v2")
            if k is None or states[k] is None:
                break
            p, st, dec = self.t.pools.pools[k], states[k], self.t.pools.dec
            tin, tout = self.sym[a], self.sym[b]
            y = need / 10 ** dec[tout]
            if y >= st["r"][tout]:
                break
            x = st["r"][tin] * y / ((st["r"][tout] - y) * (1 - p["fee"]))
            res.append((a, b, fee, int(x * 10 ** dec[tin]) + 1))
            need = int(x * 10 ** dec[tin]) + 1
        return list(reversed(res))


# ------------------------------------------------------------------------------------------ raw transaction
def raw_from_fields(tx, chain_id=56):
    """Rebuild the signed raw transaction from a pending tx's JSON fields (legacy or EIP-1559). None if unsupported
    or if the rebuilt bytes do not hash to the transaction hash."""
    h = lambda k: int(tx[k], 16) if tx.get(k) not in (None, "0x") else 0
    to = bytes.fromhex(tx["to"][2:]) if tx.get("to") else b""
    data = bytes.fromhex(tx["input"][2:])
    typ = h("type")
    if typ == 0:
        raw = rlp.encode([h("nonce"), h("gasPrice"), h("gas"), to, h("value"), data, h("v"), h("r"), h("s")])
    elif typ == 2:
        acl = [[bytes.fromhex(a["address"][2:]), [bytes.fromhex(k[2:]) for k in a["storageKeys"]]]
               for a in tx.get("accessList") or []]
        y = h("yParity") if tx.get("yParity") is not None else h("v")
        raw = b"\x02" + rlp.encode([chain_id, h("nonce"), h("maxPriorityFeePerGas"), h("maxFeePerGas"), h("gas"),
                                     to, h("value"), data, acl, y, h("r"), h("s")])
    else:
        return None
    return "0x" + raw.hex() if "0x" + keccak(raw).hex() == tx["hash"].lower() else None


# ------------------------------------------------------------------------------------------ the feed
class PublicMempool:
    def __init__(self, tracker, backrunner, url):
        self.t, self.br, self.url = tracker, backrunner, url
        self.sim = PendingSimulator(tracker)
        self.wbnb = DEX["tokens"]["WBNB"].lower()
        self.pending_pred = {}            # tx hash -> {pool index: predicted state} (for the accuracy check)
        self.stats = {"pending": 0, "router": 0, "decoded": 0, "touching": 0, "raw_ok": 0, "opps": 0}
        self.lock = threading.Lock()
        tracker.listeners.append(self.on_mined_log)

    def on_pending(self, tx, arrived_at=None):
        """Process one pending transaction (first sighting; arrived_at = first-seen time on the fastest feed).
        Returns what it was, for the feed coverage records: {"router", "decoded", "touching", "opps"}."""
        arrived_at = arrived_at or time.time()
        self.stats["pending"] += 1
        flags = {"router": False, "decoded": False, "touching": False, "opps": 0}
        router = ROUTERS.get((tx.get("to") or "").lower())
        if not router:
            return flags
        self.stats["router"] += 1
        flags["router"] = True
        try:
            swaps = decode_swaps(tx["to"], tx["input"], int(tx.get("value") or "0x0", 16), self.wbnb)
        except Exception:
            return flags
        if not swaps:
            return flags
        self.stats["decoded"] += 1
        flags["decoded"] = True
        with self.t.lock:
            if self.t.states is None:
                return flags
            if tx["hash"].lower() in self.t.mined:       # already mined and applied: applying it again = fake gap
                self.stats["already_mined"] = self.stats.get("already_mined", 0) + 1
                return flags
            states = [dict(s, r=dict(s["r"])) if s and s.get("r") else (dict(s) if s else None) for s in self.t.states]
            logs, predicted = self.sim.logs_for(swaps, states)
            head = self.t.head
        if not logs:
            return flags
        self.stats["touching"] += 1
        flags["touching"] = True
        raw = raw_from_fields(tx)
        self.stats["raw_ok"] += raw is not None
        with self.lock:
            self.pending_pred[tx["hash"].lower()] = (time.time(), predicted)
            if len(self.pending_pred) > 5000:
                for k in sorted(self.pending_pred, key=lambda k: self.pending_pred[k][0])[:1000]:
                    del self.pending_pred[k]
        bundle = {"hash": tx["hash"], "source": "public", "nextBlockNumber": head + 1, "maxBlockNumber": head + CFG["public_deadline_blocks"],
                  "arrived_at": arrived_at, "decoded_at": time.time(),
                  "txs": [{"hash": tx["hash"], "from": tx.get("from"), "to": tx.get("to"), "value": tx.get("value"),
                           "calldata": tx.get("input"), "raw": raw, "logs": logs}]}
        flags["opps"] = len(self.br.on_bundle(bundle, FREE_BUILDER))
        self.stats["opps"] += flags["opps"]
        return flags

    def on_mined_log(self, lg):
        """Real post-swap state of a pool, from the mined transaction's own event: compare with our prediction."""
        h = (lg.get("transactionHash") or "").lower()
        with self.lock:
            item = self.pending_pred.get(h)
        if not item:
            return
        k = self.t.index.get(lg["address"].lower())
        pred = item[1].get(k)
        if k is None or pred is None:
            return
        w = [int(lg["data"][2 + 64 * i: 66 + 64 * i], 16) for i in range((len(lg["data"]) - 2) // 64)]
        if lg["topics"][0] == s4.SYNC and len(w) >= 2:
            actual = {"r0": w[0], "r1": w[1]}
            err = max(abs(pred["r0"] / actual["r0"] - 1), abs(pred["r1"] / actual["r1"] - 1)) if all(w[:2]) else None
        elif lg["topics"][0] in (s4.UNI_SWAP, s4.PCS_SWAP) and len(w) >= 5:
            actual = {"sqrt": w[2], "L": w[3]}
            err = abs(pred["sqrt"] / actual["sqrt"] - 1) if actual["sqrt"] else None
        else:
            return
        self.accuracy_rows.append((time.time(), h, lg["address"], self.t.pools.pools[k]["dex"], json.dumps(pred),
                                   json.dumps(actual), err, int(lg["blockNumber"], 16)))

    def run(self):
        conn = db()
        conn.executescript(ACCURACY)
        self.accuracy_rows = []
        from live.feeds import MultiFeed, parse_feeds
        feeds = parse_feeds(CFG["mempool_feeds"]) or [("publicnode", self.url)]
        self.multi = MultiFeed(feeds, self.on_pending)          # every feed -> de-duplicated -> on_pending once
        threading.Thread(target=self.multi.run, daemon=True, name="multi_feed").start()
        while True:
            time.sleep(30)
            rows, self.accuracy_rows = self.accuracy_rows, []
            if rows:
                conn.executemany("INSERT INTO pending_accuracy (ts, tx_hash, pool, dex, predicted, actual, rel_error, "
                                 "mined_block) VALUES (?,?,?,?,?,?,?,?)", rows)
                conn.commit()
            s = self.stats
            feeds_txt = ", ".join(f"{n} {'up' if h['connected'] else 'DOWN'}" for n, h in self.multi.health().items())
            heartbeat(conn, "live_mempool", f"{feeds_txt} | {s['pending']} unique pending, {s['router']} router "
                                            f"swaps, {s['touching']} touch our pools, {s['opps']} opportunities")

    def feed(self):
        while True:
            try:
                ws = websocket.create_connection(self.url, timeout=30)
                ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                                    "params": ["newPendingTransactions", True]}))
                ack = json.loads(ws.recv())
                if "error" in ack:
                    raise RuntimeError(ack["error"])
                log.info("public mempool feed connected: %s", self.url)
                while True:
                    m = json.loads(ws.recv())
                    tx = (m.get("params") or {}).get("result")
                    if isinstance(tx, dict):
                        try:
                            self.on_pending(tx)
                        except Exception as e:
                            log.warning("pending tx %s: %s", tx.get("hash"), e)
            except Exception as e:
                log.warning("public mempool feed: %s - reconnecting", e)
                time.sleep(3)
