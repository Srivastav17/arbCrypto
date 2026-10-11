"""Multi-feed public-mempool collector (FREE sources only). Feed 1..N -> hash de-duplication -> decoder -> S6.

    MEMPOOL_FEEDS="publicnode=wss://bsc-rpc.publicnode.com,chainstack=wss://...,swiftnodes=wss://..."

Every feed subscribes to newPendingTransactions. The FIRST observation of a transaction is processed (decoder -> S6,
unchanged); later observations only record that the feed also saw it, and how much later.

Measurement (nothing here changes S6):
  * per transaction, kept in memory for `window_s` after first sight: which feeds saw it, each feed's first-seen time
  * finalized transactions are aggregated every `flush_s` into
      mempool_mask_window  - counts per COMBINATION of feeds that saw a tx (all txs / router swaps / decoded /
                             touching S6 pools / S6 opportunities) -> coverage of ANY feed subset can be computed
      mempool_feed_window  - per feed: messages, first sightings, seen-only-here, latency vs the earliest feed
                             (mean / p50 / p90), connected seconds, disconnects, errors
  * every DEX-router transaction is stored individually in mempool_dex_tx (feeds, first feed, latency per feed,
    decoded / touching / opportunities) - ~300k rows/day instead of ~14M for all transactions.
Reconnects: exponential back-off per feed; while one feed reconnects the others keep collecting (pending
transactions cannot be backfilled from a node, so a single-feed outage is a coverage gap, measured as such).
"""
import collections
import json
import statistics
import threading
import time

import requests
import websocket

from common import db, get_logger

log = get_logger("live_feeds")

SCHEMA = """
CREATE TABLE IF NOT EXISTS mempool_feed_window (
    ts REAL, window_s REAL, feed TEXT, msgs INTEGER, firsts INTEGER, only_here INTEGER, lat_n INTEGER,
    lat_mean_ms REAL, lat_p50_ms REAL, lat_p90_ms REAL, connected_s REAL, disconnects INTEGER, errors INTEGER,
    hashes_only INTEGER, bodies_fetched INTEGER, bodies_dropped INTEGER
);
CREATE TABLE IF NOT EXISTS mempool_mask_window (
    ts REAL, window_s REAL, mask TEXT, n_all INTEGER, n_router INTEGER, n_decoded INTEGER, n_touching INTEGER,
    n_opps INTEGER
);
CREATE TABLE IF NOT EXISTS mempool_dex_tx (
    hash TEXT PRIMARY KEY, first_ts REAL, first_feed TEXT, feeds TEXT, latency_ms TEXT, router INTEGER,
    decoded INTEGER, touching INTEGER, opps INTEGER
);
"""


def parse_feeds(spec):
    out = []
    for part in (spec or "").split(","):
        name, _, url = part.strip().partition("=")
        if name and url:
            out.append((name.strip(), url.strip()))
    return out


class Feed:
    def __init__(self, name, url):
        self.name, self.url = name, url
        self.reset()
        self.connected_at = None

    def reset(self):
        self.msgs = self.firsts = self.disconnects = self.errors = self.hashes_only = 0
        self.bodies_fetched = self.bodies_dropped = 0
        self.connected_s = 0.0


class MultiFeed:
    def __init__(self, feeds, on_first, window_s=120, flush_s=300, body_rpc="https://bsc-rpc.publicnode.com"):
        """feeds: [(name, url)]; on_first(tx_dict) -> flags dict (router/decoded/touching/opps) or None."""
        self.feeds = [Feed(n, u) for n, u in feeds]
        self.on_first = on_first
        self.window_s, self.flush_s = window_s, flush_s
        self.records = collections.OrderedDict()      # hash -> {"t0", "first", "seen": {feed: ts}, "flags": {}}
        self.lock = threading.Lock()
        self.body_rpc = body_rpc
        self.body_q = collections.deque(maxlen=2000)   # hash-only feeds: (hash, feed) waiting for the body
        self.http = requests.Session()
        self.reset_window()

    # ---------------------------------------------------------------- observation
    def observe(self, feed, item, ts):
        tx = item if isinstance(item, dict) else None
        h = (tx["hash"] if tx else item).lower()
        feed.msgs += 1
        with self.lock:
            rec = self.records.get(h)
            if rec is None:
                rec = {"t0": ts, "first": feed.name, "seen": {feed.name: ts}, "flags": {}}
                self.records[h] = rec
                first = True
            elif feed.name in rec["seen"]:
                return
            else:
                rec["seen"][feed.name] = ts
                first = False
        if not first:
            return
        feed.firsts += 1
        if tx is None:
            feed.hashes_only += 1
            if len(self.body_q) == self.body_q.maxlen:
                feed.bodies_dropped += 1
            self.body_q.append((h, feed))
            return
        self.process(rec, tx)

    def process(self, rec, tx):
        try:
            rec["flags"] = self.on_first(tx, rec["t0"]) or {}        # t0 = first-seen time on the fastest feed
        except Exception as e:
            log.warning("processing %s: %s", tx.get("hash"), e)

    def body_worker(self):
        """Feeds that send hashes only: fetch the body (rate-limited by the queue) so the tx can still be processed."""
        while True:
            if not self.body_q:
                time.sleep(0.05)
                continue
            h, feed = self.body_q.popleft()
            with self.lock:
                rec = self.records.get(h)
            if rec is None or rec["flags"]:
                continue
            try:
                tx = self.http.post(self.body_rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionByHash",
                                                         "params": [h]}, timeout=5).json().get("result")
            except Exception:
                tx = None
            if tx:
                feed.bodies_fetched += 1
                self.process(rec, tx)

    # ---------------------------------------------------------------- feeds
    def run_feed(self, feed):
        if feed.url.startswith("http"):
            return self.run_http_feed(feed)
        backoff = 1
        while True:
            try:
                ws = websocket.create_connection(feed.url, timeout=30)
                ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                                    "params": ["newPendingTransactions", True]}))
                ack = json.loads(ws.recv())
                if "error" in ack:
                    raise RuntimeError(f"subscription refused: {ack['error']}")
                feed.connected_at, backoff = time.time(), 1
                log.info("feed %s connected", feed.name)
                while True:
                    m = json.loads(ws.recv())
                    if m.get("method") == "eth_subscription":
                        self.observe(feed, m["params"]["result"], time.time())
            except Exception as e:
                feed.errors += 1
                if feed.connected_at:
                    feed.disconnects += 1
                    feed.connected_s += time.time() - feed.connected_at
                    feed.connected_at = None
                log.warning("feed %s: %s - reconnecting in %ds", feed.name, str(e)[:120], backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def run_http_feed(self, feed, poll_s=0.5):
        """HTTP-only node: eth_newPendingTransactionFilter + eth_getFilterChanges polling (hashes; bodies are fetched
        through the body queue). The filter is re-created whenever the node forgets it."""
        s, backoff, fid = requests.Session(), 1, None
        call = lambda m, p: s.post(feed.url, json={"jsonrpc": "2.0", "id": 1, "method": m, "params": p}, timeout=10).json()
        while True:
            try:
                if fid is None:
                    r = call("eth_newPendingTransactionFilter", [])
                    if "result" not in r:
                        raise RuntimeError(f"pending filter refused: {r.get('error')}")
                    fid, feed.connected_at, backoff = r["result"], time.time(), 1
                    log.info("feed %s polling (HTTP filter)", feed.name)
                r = call("eth_getFilterChanges", [fid])
                if "result" not in r:
                    raise RuntimeError(f"filter lost: {r.get('error')}")
                now = time.time()
                for h in r["result"]:
                    self.observe(feed, h, now)
                time.sleep(poll_s)
            except Exception as e:
                fid = None
                feed.errors += 1
                if feed.connected_at:
                    feed.disconnects += 1
                    feed.connected_s += time.time() - feed.connected_at
                    feed.connected_at = None
                log.warning("feed %s: %s - retrying in %ds", feed.name, str(e)[:120], backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)

    # ---------------------------------------------------------------- aggregation
    def reset_window(self):
        self.win_start = time.time()
        self.masks = collections.defaultdict(lambda: [0, 0, 0, 0, 0])   # all, router, decoded, touching, opps
        self.lat = collections.defaultdict(list)
        self.only = collections.Counter()
        self.dex_rows = []

    def finalize(self, now):
        """Move transactions older than window_s from memory into the window aggregates."""
        done = []
        with self.lock:
            while self.records:
                h, rec = next(iter(self.records.items()))
                if now - rec["t0"] < self.window_s:
                    break
                self.records.popitem(last=False)
                done.append((h, rec))
        for h, rec in done:
            seen, f = rec["seen"], rec["flags"]
            key = "+".join(sorted(seen))
            m = self.masks[key]
            m[0] += 1
            m[1] += bool(f.get("router"))
            m[2] += bool(f.get("decoded"))
            m[3] += bool(f.get("touching"))
            m[4] += int(f.get("opps") or 0)
            if len(seen) == 1:
                self.only[rec["first"]] += 1
            for name, ts in seen.items():
                if name != rec["first"]:
                    self.lat[name].append((ts - rec["t0"]) * 1000)
            if f.get("router"):
                self.dex_rows.append((h, rec["t0"], rec["first"], key,
                                      json.dumps({n: round((t - rec["t0"]) * 1000, 1) for n, t in seen.items()}),
                                      1, int(bool(f.get("decoded"))), int(bool(f.get("touching"))),
                                      int(f.get("opps") or 0)))

    def flush(self, conn, now):
        win = now - self.win_start
        for fd in self.feeds:
            if fd.connected_at:
                fd.connected_s += now - fd.connected_at
                fd.connected_at = now
            lat = sorted(self.lat.get(fd.name, []))
            q = (lambda p: lat[min(len(lat) - 1, int(p * len(lat)))]) if lat else (lambda p: None)
            conn.execute("INSERT INTO mempool_feed_window VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (now, win, fd.name, fd.msgs, fd.firsts, self.only.get(fd.name, 0), len(lat),
                          statistics.fmean(lat) if lat else None, q(0.5), q(0.9), fd.connected_s, fd.disconnects,
                          fd.errors, fd.hashes_only, fd.bodies_fetched, fd.bodies_dropped))
            fd.reset()
        for key, m in self.masks.items():
            conn.execute("INSERT INTO mempool_mask_window VALUES (?,?,?,?,?,?,?,?)", (now, win, key, *m))
        conn.executemany("INSERT OR IGNORE INTO mempool_dex_tx VALUES (?,?,?,?,?,?,?,?,?)", self.dex_rows)
        conn.commit()
        self.reset_window()

    def run(self):
        conn = db()
        conn.executescript(SCHEMA)
        for fd in self.feeds:
            threading.Thread(target=self.run_feed, args=(fd,), daemon=True, name=f"feed:{fd.name}").start()
        threading.Thread(target=self.body_worker, daemon=True, name="feed_bodies").start()
        log.info("multi-feed collector: %s", ", ".join(f.name for f in self.feeds))
        while True:
            time.sleep(5)
            now = time.time()
            self.finalize(now)
            if now - self.win_start >= self.flush_s:
                self.flush(conn, now)

    def health(self):
        return {f.name: {"connected": bool(f.connected_at), "msgs": f.msgs, "firsts": f.firsts,
                         "disconnects": f.disconnects, "errors": f.errors} for f in self.feeds}
