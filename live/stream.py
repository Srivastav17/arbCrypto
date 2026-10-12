"""Real-time backrun detection: pending trades (BlockRazor private stream) applied to live pool state.

  PoolTracker   - every tracked pool's state at the chain head, kept current by a WebSocket log subscription
                  (eth_subscribe "logs"); fully re-read from the chain every `resync_s` so a missed event cannot drift.
  stream_bundles- BlockRazor private-mempool stream (SSE). Each pending bundle carries its transactions' event LOGS
                  as they will execute, so the pools' post-trade state comes from the same Sync/Swap events the
                  replay engine already uses - no simulation needed.
  Backrunner    - for each pending bundle that touches our pools: copy the head state, apply the bundle's logs, run
                  the engine's own gap maths (s4_dex.evaluate) and hand profitable gaps to the executor, together with
                  the bundle hash (the backrun target) and the auction parameters.

Nothing here sends anything; the executor (live/executor.py) and its risk gate decide.
"""
import json
import threading
import time

import requests
import websocket

from common import Rpc, get_logger
from config import BSC_RPC_CALLS, DEX, TRADING as CFG
import s4_dex as s4

log = get_logger("live_stream")
TOPICS = [s4.SYNC, s4.UNI_SWAP, s4.PCS_SWAP, s4.MINT, s4.BURN]


class PoolTracker:
    def __init__(self, wss_url, rpc=None, resync_s=30):
        self.wss_url, self.resync_s = wss_url, resync_s
        self.rpc = rpc or Rpc(BSC_RPC_CALLS)
        self.pools = s4.shared_pools(self.rpc)
        self.index = {p["pair"].lower(): i for i, p in enumerate(self.pools.pools)}
        self.pair_of = [tuple(sorted((p["t0"], p["t1"]))) for p in self.pools.pools]
        self.lock = threading.RLock()
        self.states, self.head, self.synced_at, self.events = None, 0, 0, 0
        self.gas_usd = 0.0
        self.listeners = []                    # called with every mined pool log
        self.mined = {}                        # tx hash -> block, of recent mined txs that moved our pools

    def resync(self):
        url = self.rpc.url
        head = int(self.rpc.call("eth_blockNumber", [], url=url), 16)
        states = self.pools.reserves(hex(head), url)
        with self.lock:
            s4.refresh_ticks(self.pools, states, hex(head), url, force=not self.pools.ticks)
            self.states, self.head, self.synced_at = states, head, time.time()
            px = s4.usd_prices(self.pools, states)
            self.gas_usd = DEX["gas_units"] * CFG["gas_price_gwei"] * 1e-9 * px.get("WBNB", 0)

    def on_log(self, lg):
        if lg.get("removed"):              # chain reorg: the state is no longer trustworthy
            self.synced_at = 0
            return
        k = self.index.get(lg["address"].lower())
        with self.lock:
            if k is None or self.states is None or self.states[k] is None:
                return
            s4.apply_log(self.pools, k, lg, self.states)
            self.head = max(self.head, int(lg["blockNumber"], 16))
            self.events += 1
            # its effect is now IN the state: a late pending notice of the same tx must not be applied again
            self.mined[(lg.get("transactionHash") or "").lower()] = self.head
            if len(self.mined) > 10000:                  # keep ~the last 300 blocks (~2 min)
                self.mined = {h: b for h, b in self.mined.items() if b >= self.head - 300}
        for fn in self.listeners:              # e.g. the free mempool's prediction-accuracy check
            try:
                fn(lg)
            except Exception as e:
                log.warning("log listener: %s", e)

    def run(self):
        """Blocking: subscribe, apply every log, resync periodically; reconnect on any failure."""
        while True:
            try:
                self.resync()
                ws = websocket.create_connection(self.wss_url, timeout=30)
                ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                                    "params": ["logs", {"address": list(self.index), "topics": [TOPICS]}]}))
                ack = json.loads(ws.recv())
                if "error" in ack:
                    raise RuntimeError(f"subscription refused: {ack['error']}")
                log.info("tracking %d pools in real time from block %d", len(self.index), self.head)
                while True:
                    msg = json.loads(ws.recv())
                    if msg.get("method") == "eth_subscription":
                        self.on_log(msg["params"]["result"])
                    if time.time() - self.synced_at > self.resync_s:
                        self.resync()
            except Exception as e:
                log.warning("pool tracker: %s - reconnecting", e)
                time.sleep(2)

    def snapshot(self):
        with self.lock:
            return [dict(s) if s else None for s in self.states], self.head


def stream_bundles(url, token):
    """Yield pending bundles from the BlockRazor private-mempool SSE stream forever (reconnects)."""
    while True:
        try:
            with requests.get(url, headers={"Authorization": f"Bearer {token}"}, stream=True, timeout=(10, 60)) as r:
                r.raise_for_status()
                log.info("private stream connected: %s", url)
                for line in r.iter_lines(decode_unicode=True):
                    if line and line.startswith("data:"):
                        try:
                            yield json.loads(line[5:].strip())
                        except ValueError:
                            continue
        except Exception as e:
            log.warning("private stream: %s - reconnecting", e)
            time.sleep(2)


class Backrunner:
    """Pending bundle -> backrun opportunities (same dict shape as Strategy 6, plus target/auction fields)."""

    def __init__(self, tracker, submit, endpoint):
        self.t, self.submit, self.endpoint = tracker, submit, endpoint
        self.stats = {"bundles": 0, "touching": 0, "opps": 0, "skipped_liquidity": 0}

    def on_bundle(self, b, endpoint=None):
        self.stats["bundles"] += 1
        t = self.t
        logs = [lg for tx in b.get("txs", []) for lg in (tx.get("logs") or [])
                if lg.get("address", "").lower() in t.index and lg.get("topics")]
        if not logs:
            return []
        self.stats["touching"] += 1
        if any(lg["topics"][0] in (s4.MINT, s4.BURN) for lg in logs):
            self.stats["skipped_liquidity"] += 1     # would change the shared tick maps; rare for swaps
            return []
        gaps, head = self.price(b, logs)
        if gaps is None:
            return []
        out, now = [], time.time()
        for pair, lst in gaps.items():
            best = max((g for g in lst if g["net_usd"] > 0), key=lambda g: g["net_usd"], default=None)
            if best is None:
                continue
            nxt = int(b.get("nextBlockNumber") or t.head + 1)
            opp = {"block": nxt - 1, "tx_index": None, "tx_hash": b.get("hash"), "gap": best, "detected_at": now,
                   "arrived_at": b.get("arrived_at", now), "decoded_at": b.get("decoded_at", now),
                   "detect_head": head,
                   # measurement only: the same S6 calculation again on the LATEST pool state (used at paper-ready)
                   "_recheck": (lambda route=best["route"], bb=b, lg=logs: self.recheck(bb, lg, route)),
                   "target_block": nxt, "max_block": int(b.get("maxBlockNumber") or nxt),
                   "trigger": {"hash": b.get("hash"), "endpoint": endpoint or self.endpoint,
                               "state": b.get("state"),          # storage changes (stream URL with ?state=true)
                               "proxy_bid": b.get("proxyBidContract"), "refund_address": b.get("refundAddress"),
                               "refund_cfg": int(b.get("refundCfg") or 0),
                               "source": b.get("source", "private"),   # "public" = free mempool feed
                               "txs": [{k: tx.get(k) for k in ("hash", "from", "to", "value", "calldata", "raw")}
                                       for tx in b.get("txs", [])]}}
            out.append(opp)
            self.stats["opps"] += 1
            self.submit(opp)
        return out

    def price(self, b, logs):
        """The pending trade's logs applied to a copy of the live state, priced with S6's evaluate().
        Returns (gaps by pair, head) or (None, head)."""
        t = self.t
        with t.lock:                                  # tick maps must not change while we price
            if t.states is None:
                return None, t.head
            states = [dict(s) if s else None for s in t.states]
            touched = set()
            for lg in logs:
                k = t.index[lg["address"].lower()]
                if states[k] is None:
                    continue
                s4.apply_log(t.pools, k, dict(lg, blockNumber=hex(b.get("nextBlockNumber", t.head + 1))), states)
                touched.add(t.pair_of[k])
            px = s4.usd_prices(t.pools, states)
            gaps = s4.evaluate(t.pools, states, px, t.gas_usd, touched) if touched and "WBNB" in px else {}
            return gaps, t.head

    def recheck(self, b, logs, route):
        """Is the SAME route still profitable if the trigger lands now, on the latest pool state?
        Returns (net_usd or None, head now)."""
        gaps, head = self.price(b, logs)
        same = [g for lst in (gaps or {}).values() for g in lst if g["route"] == route]
        return (max(g["net_usd"] for g in same) if same else None), head


def stream_urls():
    """Every configured regional stream (BlockRazor: different regions carry different flow), with ?state=true so
    each pending bundle carries its storage changes - the execution check needs them to rebuild the post-trade state."""
    out = []
    for u in CFG["stream_url"].split(","):
        u = u.strip()
        if u and CFG["stream_state"] and "state=" not in u:
            u += ("&" if "?" in u else "?") + "state=true"
        if u:
            out.append(u)
    return out


def endpoint_of(url):
    """Bundles must be sent to the same domain the stream came from."""
    return url.split("/stream", 1)[0]


def run(submit):
    """Real-time pending-trade detection. One pool tracker (BSC_WSS) feeds every source:
      FREE  - the public mempool (PUBLIC_MEMPOOL=true, default; free WebSocket node), live/pending.py
      PAID  - BlockRazor private stream, only if BLOCKRAZOR_STREAM_URL + BLOCKRAZOR_TOKEN are ever set."""
    if not CFG["bsc_wss"]:
        log.info("real-time detection off (BSC_WSS not set)")
        return
    from common import db, heartbeat
    tracker = PoolTracker(CFG["bsc_wss"])
    threading.Thread(target=tracker.run, daemon=True, name="pool_tracker").start()
    while tracker.states is None:
        time.sleep(0.5)
    br = Backrunner(tracker, submit, "")
    if CFG["public_mempool"]:
        from live.pending import PublicMempool
        threading.Thread(target=PublicMempool(tracker, br, CFG["mempool_wss"]).run, daemon=True,
                         name="public_mempool_loop").start()
    urls = stream_urls() if (CFG["stream_url"] and CFG["stream_token"]) else []
    seen, order, lock = set(), [], threading.Lock()

    def consume(url):
        for bundle in stream_bundles(url, CFG["stream_token"]):
            h = bundle.get("hash")
            with lock:                               # the same bundle can arrive from several regions
                if h in seen:
                    continue
                seen.add(h)
                order.append(h)
                if len(order) > 20000:
                    seen.discard(order.pop(0))
            try:
                br.on_bundle(bundle, endpoint_of(url))
            except Exception as e:
                log.warning("bundle %s: %s", h, e)

    for u in urls:
        threading.Thread(target=consume, args=(u,), daemon=True, name=f"stream:{endpoint_of(u)}").start()
    conn = db()
    while True:
        time.sleep(30)
        st = br.stats
        heartbeat(conn, "live_stream", f"{len(urls)} paid stream(s), free mempool "
                                       f"{'on' if CFG['public_mempool'] else 'off'}, head {tracker.head}, "
                                       f"{tracker.events} pool events, "
                                       f"{st['bundles']} bundles, {st['touching']} touch our pools, "
                                       f"{st['opps']} opportunities")
