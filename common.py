"""Shared helpers: HTTP with retries, SQLite, BSC JSON-RPC client, logging."""
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

import requests
from eth_abi import decode, encode
from eth_hash.auto import keccak

ROOT = Path(__file__).parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
(DATA / "logs").mkdir(exist_ok=True)
DB_PATH = DATA / "paper.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS funding_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT, symbol TEXT, opened_at REAL, closed_at REAL,
    qty REAL, notional_usd REAL,
    spot_entry REAL, perp_entry REAL, spot_exit REAL, perp_exit REAL,
    entry_apr REAL, fees_usd REAL DEFAULT 0, funding_usd REAL DEFAULT 0,
    mtm_pnl_usd REAL DEFAULT 0, pnl_usd REAL, max_up_move REAL DEFAULT 0,
    last_funding_ts REAL, low_count INTEGER DEFAULT 0,
    status TEXT, close_reason TEXT
);
CREATE TABLE IF NOT EXISTS funding_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER, ts REAL, rate REAL, amount_usd REAL,
    UNIQUE(position_id, ts)
);
CREATE TABLE IF NOT EXISTS cross_opps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, symbol TEXT, buy_ex TEXT, sell_ex TEXT,
    gross_top REAL, size_usd REAL, net_profit_usd REAL, net_pct REAL,
    confirmed INTEGER, episode_age_s REAL, flag TEXT
);
CREATE TABLE IF NOT EXISTS liq_events (
    tx_hash TEXT, log_index INTEGER, block INTEGER, ts REAL,
    liquidator TEXT, tx_from TEXT, tx_to TEXT, borrower TEXT,
    repay_market TEXT, collateral_market TEXT,
    repay_usd REAL, seized_usd REAL, est_net_bonus_usd REAL,
    gas_price_gwei REAL, gas_cost_usd REAL, tx_index INTEGER,
    PRIMARY KEY (tx_hash, log_index)
);
CREATE TABLE IF NOT EXISTS dex_episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route TEXT, first_block INTEGER, last_block INTEGER, blocks_open INTEGER,
    first_ts REAL, last_ts REAL,
    best_profit_usd REAL, gas_usd REAL, best_net_usd REAL, best_input_usd REAL
);
CREATE TABLE IF NOT EXISTS xfund_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coin TEXT, other_ex TEXT, delta_side TEXT, opened_at REAL, closed_at REAL,
    qty REAL, notional_usd REAL, delta_entry REAL, other_entry REAL, delta_exit REAL, other_exit REAL,
    entry_apr REAL, cur_apr REAL, fees_usd REAL DEFAULT 0, funding_usd REAL DEFAULT 0,
    mtm_pnl_usd REAL DEFAULT 0, pnl_usd REAL, max_leg_move REAL DEFAULT 0, low_count INTEGER DEFAULT 0,
    status TEXT, close_reason TEXT
);
CREATE TABLE IF NOT EXISTS cross_rebalances (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, symbol TEXT, moved_usd REAL, cost_usd REAL
);
CREATE TABLE IF NOT EXISTS dex_sizes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, block INTEGER, ts REAL, size_inr INTEGER, route TEXT, net_usd REAL
);
CREATE TABLE IF NOT EXISTS dex_gross_episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT, first_block INTEGER, last_block INTEGER,
    blocks_open INTEGER, first_ts REAL, best_gross_usd REAL, best_net_usd REAL
);
CREATE TABLE IF NOT EXISTS intra_opps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, block INTEGER, ts REAL, tx_index INTEGER, tx_hash TEXT,
    route TEXT, gross_usd REAL, net_usd REAL, input_usd REAL, sizes TEXT,
    closed_block INTEGER, closed_tx_index INTEGER, closed_tx_hash TEXT, txs_open INTEGER, outcome TEXT
);
CREATE INDEX IF NOT EXISTS ix_dex_sizes ON dex_sizes (size_inr, ts);
CREATE INDEX IF NOT EXISTS ix_intra_ts ON intra_opps (ts);
CREATE TABLE IF NOT EXISTS dex_coverage (
    id INTEGER PRIMARY KEY AUTOINCREMENT, from_block INTEGER, to_block INTEGER, status TEXT, note TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS paper_exec (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, block INTEGER, tx_index INTEGER, tx_hash TEXT,
    pair TEXT, route TEXT, buy_dex TEXT, sell_dex TEXT, buy_pool TEXT, sell_pool TEXT, token_in TEXT, token_mid TEXT,
    amount_in REAL, amount_in_usd REAL, pred_mid_out REAL, pred_out REAL, pred_gross_usd REAL, pred_fees_usd REAL,
    pred_gas_usd REAL, pred_net_usd REAL, min_mid_out REAL, min_profit REAL,
    actual_mid_out REAL, actual_out REAL, actual_profit_tokens REAL, actual_gross_usd REAL,
    gas_used INTEGER, gas_price_gwei REAL, actual_gas_usd REAL, actual_net_usd REAL,
    status TEXT, reason TEXT, fork_block INTEGER, replayed_txs INTEGER, contract TEXT, latency_s REAL
);
CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS ix_cross_route ON cross_opps (symbol, buy_ex, ts);
CREATE INDEX IF NOT EXISTS ix_cross_ts ON cross_opps (ts);
CREATE INDEX IF NOT EXISTS ix_dex_ts ON dex_episodes (first_ts);
CREATE INDEX IF NOT EXISTS ix_liq_ts ON liq_events (ts);
CREATE INDEX IF NOT EXISTS ix_liq_tx ON liq_events (tx_hash);
CREATE TABLE IF NOT EXISTS heartbeat (strategy TEXT PRIMARY KEY, ts REAL, note TEXT);
"""


def db():
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.executescript(SCHEMA)
        c.execute("INSERT OR IGNORE INTO state VALUES ('started_at', ?)", (str(time.time()),))
        cols = {r[1] for r in c.execute("PRAGMA table_info(xfund_positions)")}
        if "last_accrual_ts" not in cols:
            c.execute("ALTER TABLE xfund_positions ADD COLUMN last_accrual_ts REAL")
        if "base_ex" not in cols:   # NULL = Delta (positions opened before Binance-vs-Bybit pairs existed)
            c.execute("ALTER TABLE xfund_positions ADD COLUMN base_ex TEXT")
        pe_cols = {r[1] for r in c.execute("PRAGMA table_info(paper_exec)")}
        for col in ("block_ts", "detect_latency_s", "queue_s", "exec_latency_s"):
            if col not in pe_cols:
                c.execute(f"ALTER TABLE paper_exec ADD COLUMN {col} REAL")
        co_cols = {r[1] for r in c.execute("PRAGMA table_info(cross_opps)")}
        for col, typ in (("requested_size_usd", "REAL"), ("requested_net_usd", "REAL"), ("cap_reason", "TEXT"),
                         ("inv_delta", "TEXT")):
            if col not in co_cols:
                c.execute(f"ALTER TABLE cross_opps ADD COLUMN {col} {typ}")
        if "detail" not in {r[1] for r in c.execute("PRAGMA table_info(cross_rebalances)")}:
            c.execute("ALTER TABLE cross_rebalances ADD COLUMN detail TEXT")
        if "complete" not in {r[1] for r in c.execute("PRAGMA table_info(dex_gross_episodes)")}:
            c.execute("ALTER TABLE dex_gross_episodes ADD COLUMN complete INTEGER DEFAULT 1")


def heartbeat(conn, strategy, note=""):
    conn.execute("INSERT OR REPLACE INTO heartbeat VALUES (?,?,?)", (strategy, time.time(), note))
    conn.commit()


def get_state(conn, k, default=None):
    row = conn.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def set_state(conn, k, v):
    conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (k, str(v)))
    conn.commit()


def mark_started(conn, strategy, ts=None):
    """Remember when a strategy first ran, so its monthly rate uses its own running time."""
    conn.execute("INSERT OR IGNORE INTO state VALUES (?,?)", (f"started_at:{strategy}", str(ts or time.time())))
    conn.commit()


def strategy_days(conn, strategy, since=0):
    now = time.time()
    start = float(get_state(conn, f"started_at:{strategy}") or get_state(conn, "started_at") or now)
    return max(0.0, (now - max(start, since)) / 86400)


def get_logger(name):
    log = logging.getLogger(name)
    if not log.handlers:
        log.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
        # ARB_LOG lets diagnostic scripts keep their output out of the live strategy logs
        fh = logging.FileHandler(DATA / "logs" / f"{os.environ.get('ARB_LOG', name)}.log", encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
        if sys.stderr is not None:  # pythonw (background mode) has no console
            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            log.addHandler(sh)
    return log


def get_json(session, url, params=None, timeout=10, retries=3):
    for attempt in range(retries):
        try:
            r = session.get(url, params=params, timeout=timeout)
            if r.status_code == 429 or r.status_code == 418:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError):
            if attempt == retries - 1:
                raise
            time.sleep(1 + attempt)
    raise RuntimeError(f"rate limited: {url}")


# ---------------- BSC JSON-RPC ----------------

def selector(sig):
    return "0x" + keccak(sig.encode()).hex()[:8]


def topic(sig):
    return "0x" + keccak(sig.encode()).hex()


class RpcError(Exception):
    pass


def _check_send(method):
    from live.broadcast import check   # imported lazily: live.broadcast must stay importable without common
    check(method)


class Rpc:
    """JSON-RPC client. `url` may be a comma-separated list; requests rotate across them."""
    BATCH_LIMIT = 20  # public BSC nodes reject bigger batches

    def __init__(self, url):
        self.urls = [u.strip() for u in url.split(",") if u.strip()]
        self.s = requests.Session()
        self._id = 0
        self._n = 0

    @property
    def url(self):
        self._n += 1
        return self.urls[self._n % len(self.urls)]

    def call(self, method, params, retries=4, url=None):
        _check_send(method)                      # broadcast gate: refuses send methods without a LIVE permit
        for attempt in range(retries):
            self._id += 1
            try:
                j = self.s.post(url or self.url, json={"jsonrpc": "2.0", "id": self._id,
                                                "method": method, "params": params}, timeout=30).json()
            except (requests.RequestException, ValueError):
                if attempt == retries - 1:
                    raise
                time.sleep(1 + attempt)
                continue
            if "error" in j:
                err_text = str(j["error"]).lower()
                if ("rate limit" in err_text or "limit exceeded" in err_text) and attempt < retries - 1:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise RpcError(str(j["error"]))
            return j["result"]

    def batch(self, calls, url=None):
        """calls: list of (method, params). Returns results in order (None on per-call error).
        All chunks go to the same node so they read the same chain state."""
        url = url or self.url
        results = []
        for i in range(0, len(calls), self.BATCH_LIMIT):
            results += self._batch(calls[i:i + self.BATCH_LIMIT], url)
        return results

    def _batch(self, calls, url, retries=3):
        for method, _ in calls:
            _check_send(method)
        err = None
        for attempt in range(retries):
            payload = []
            for method, params in calls:
                self._id += 1
                payload.append({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
            try:
                out = self.s.post(url, json=payload, timeout=30).json()
            except (requests.RequestException, ValueError) as e:
                err = e
                if attempt < retries - 1:
                    time.sleep(1 + attempt)
                continue
            if isinstance(out, dict):
                out = [out]
            by_id = {x.get("id"): x for x in out}
            res = [by_id.get(p["id"], {}).get("result") for p in payload]
            if any(r is not None for r in res):
                return res
            err = next((x.get("error") for x in out if x.get("error")), None)
            if attempt < retries - 1:   # rate limits need a longer pause than network blips
                time.sleep((3 if "limit" in str(err).lower() else 1) * (attempt + 1))
        raise RpcError(f"batch failed: {err}")

    def eth_call(self, to, data, block="latest"):
        return self.call("eth_call", [{"to": to, "data": data}, block])

    def call_fn(self, to, sig, arg_types=(), args=(), out_types=("uint256",), block="latest"):
        data = selector(sig) + (encode(list(arg_types), list(args)).hex() if arg_types else "")
        res = self.eth_call(to, data, block)
        return decode(list(out_types), bytes.fromhex(res[2:]))

    def block_number(self):
        return int(self.call("eth_blockNumber", []), 16)
