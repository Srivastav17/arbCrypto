"""Strategy 3 - DeFi liquidations on Venus (BSC core pool), paper / market study.

Records every real liquidation as it happens on-chain: size, estimated bonus,
gas paid and WHO won it. This answers the key questions before building a real
liquidator: how much money is there per day, and how concentrated are the winners?
"""
import time

from eth_abi import decode

from common import Rpc, RpcError, db, get_logger, get_state, heartbeat, mark_started, set_state, topic
from config import BSC_RPC, BSC_RPC_CALLS, LIQ as CFG

log = get_logger("s3_liquidation")
LIQ_TOPIC = topic("LiquidateBorrow(address,address,uint256,address,uint256)")
VBNB = "0xa07c5b74c9b40447a954e1466938b865b6bbea36"


class Venus:
    def __init__(self, rpc):
        self.rpc = rpc
        comp = CFG["comptroller"]
        self.markets = [m.lower() for m in rpc.call_fn(comp, "getAllMarkets()", out_types=("address[]",))[0]]
        self.oracle = rpc.call_fn(comp, "oracle()", out_types=("address",))[0]
        self.symbols = {}
        for m in self.markets:
            try:
                self.symbols[m] = rpc.call_fn(m, "symbol()", out_types=("string",))[0]
            except Exception:
                self.symbols[m] = m[:10]
        self.prices, self.rates, self.price_ts = {}, {}, 0
        self.fails = {m: 0 for m in self.markets}   # consecutive price-read failures per market
        log.info("Venus core pool: %d markets, oracle %s", len(self.markets), self.oracle)

    def refresh_prices(self):
        if time.time() - self.price_ts < 600:
            return
        for m in self.markets:
            try:
                self.prices[m] = self.rpc.call_fn(self.oracle, "getUnderlyingPrice(address)",
                                                  ("address",), (m,))[0]
                self.rates[m] = self.rpc.call_fn(m, "exchangeRateStored()")[0]
                self.fails[m] = 0
            except Exception:
                self.fails[m] += 1
        pending = [m for m in self.markets if self.fails[m] and not self.given_up(m)]
        if pending:
            log.info("price refresh: %d markets failed, will retry", len(pending))
        else:
            self.price_ts = time.time()

    def given_up(self, market):
        """After 3 failed refreshes in a row a market is treated as unpriceable (e.g. delisted)."""
        return self.fails.get(market, 0) >= 3

    def priced(self, market, need_rate=False):
        if market not in self.fails:   # market listed after startup: price it now
            self.fails[market] = 0
            try:
                self.prices[market] = self.rpc.call_fn(self.oracle, "getUnderlyingPrice(address)",
                                                       ("address",), (market,))[0]
                self.rates[market] = self.rpc.call_fn(market, "exchangeRateStored()")[0]
            except Exception:
                self.fails[market] = 3   # cannot price it - record the event without USD values
                log.warning("market %s not in core pool list and has no price", market)
        ok = self.prices.get(market) and (self.rates.get(market) or not need_rate)
        return bool(ok) or self.given_up(market)

    def usd(self, market, raw_underlying):
        return raw_underlying * self.prices.get(market, 0) / 1e36

    def bnb_usd(self):
        return self.prices.get(VBNB, 0) / 1e18


def fetch_logs(rpc, addresses, frm, to, chunk):
    out, i = [], 0
    while i < len(addresses):
        part = addresses[i:i + chunk]
        try:
            out += rpc.call("eth_getLogs", [{"fromBlock": hex(frm), "toBlock": hex(to),
                                             "address": part, "topics": [LIQ_TOPIC]}])
            i += chunk
            time.sleep(0.3)  # stay under the free node's rate limit
        except RpcError as e:
            if "blocked" in str(e).lower() and chunk > 1:
                chunk = max(1, chunk // 2)
                log.info("RPC rejected address batch, using chunk=%d", chunk)
                continue
            raise
    return out, chunk


def main():
    conn = db()
    logs_rpc = Rpc(BSC_RPC)        # serves eth_getLogs
    rpc = Rpc(BSC_RPC_CALLS)       # everything else
    venus = Venus(rpc)
    chunk = CFG["address_chunk"]
    span = CFG["max_block_span"]
    block_ts = {}
    last = int(get_state(conn, "liq_last_block", 0))
    mark_started(conn, "s3_liquidation")
    log.info("liquidation watcher started")
    while True:
        try:
            head = logs_rpc.block_number() - 30  # load-balanced nodes can lag each other ~20 blocks
            if last == 0 or head - last > 8000:   # first run, or we were offline too long
                if last:
                    log.warning("gap of %d blocks (was offline) - skipping ahead", head - last)
                last = head - CFG["start_blocks_back"]
            venus.refresh_prices()
            while last < head:
                frm, to = last + 1, min(head, last + span)
                try:
                    logs, chunk = fetch_logs(logs_rpc, venus.markets, frm, to, chunk)
                except RpcError as e:
                    if span > 50:   # e.g. "range/result too large" - retry with a smaller range
                        span = max(50, span // 2)
                        log.info("getLogs failed (%s), block span now %d", str(e)[:80], span)
                        continue
                    raise
                span = min(CFG["max_block_span"], span * 2)
                for lg in logs:
                    store_event(conn, rpc, venus, lg, block_ts)
                last = to
                set_state(conn, "liq_last_block", last)
            n = conn.execute("SELECT COUNT(*) FROM liq_events").fetchone()[0]
            heartbeat(conn, "s3_liquidation", f"block {head}, {n} liquidations recorded")
        except Exception as e:
            log.warning("cycle error: %s", e)
            heartbeat(conn, "s3_liquidation", f"retrying from block {last}: {str(e)[:80]}")
        time.sleep(CFG["poll_seconds"])


def store_event(conn, rpc, venus, lg, block_ts):
    tx_hash, log_index = lg["transactionHash"], int(lg["logIndex"], 16)
    if conn.execute("SELECT 1 FROM liq_events WHERE tx_hash=? AND log_index=?", (tx_hash, log_index)).fetchone():
        return
    liquidator, borrower, repay, collat, seize = decode(
        ["address", "address", "uint256", "address", "uint256"], bytes.fromhex(lg["data"][2:]))
    repay_mkt, collat = lg["address"].lower(), collat.lower()
    blk = int(lg["blockNumber"], 16)
    if blk not in block_ts:
        block_ts[blk] = int(rpc.call("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
    tx = rpc.call("eth_getTransactionByHash", [tx_hash])
    rcpt = rpc.call("eth_getTransactionReceipt", [tx_hash])
    gas_price = int(tx.get("gasPrice") or "0x0", 16)
    gas_cost_usd = int(rcpt["gasUsed"], 16) * gas_price / 1e18 * venus.bnb_usd()
    if conn.execute("SELECT 1 FROM liq_events WHERE tx_hash=?", (tx_hash,)).fetchone():
        gas_cost_usd = 0.0   # gas is per transaction - already counted on its first liquidation
    if not (venus.priced(repay_mkt) and venus.priced(collat, need_rate=True) and venus.priced(VBNB)):
        # leave the block range unprocessed so this event is stored later with real prices
        raise RuntimeError(f"prices not loaded for {repay_mkt}/{collat}")
    repay_usd = venus.usd(repay_mkt, repay)
    seized_underlying = seize * venus.rates.get(collat, 0) / 1e18
    seized_usd = venus.usd(collat, seized_underlying)
    est_net = seized_usd - repay_usd - seized_usd * CFG["treasury_cut_of_seized"]
    conn.execute("INSERT OR IGNORE INTO liq_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (tx_hash, log_index, blk, block_ts[blk], liquidator.lower(), tx["from"].lower(),
                  (tx.get("to") or "").lower(), borrower.lower(),
                  venus.symbols.get(repay_mkt, repay_mkt), venus.symbols.get(collat, collat),
                  repay_usd, seized_usd, est_net, gas_price / 1e9, gas_cost_usd,
                  int(tx["transactionIndex"], 16)))
    conn.commit()
    log.info("LIQUIDATION repay $%.2f %s -> seize %s, est bonus $%.2f, gas $%.3f, winner %s",
             repay_usd, venus.symbols.get(repay_mkt), venus.symbols.get(collat), est_net,
             gas_cost_usd, tx["from"])


if __name__ == "__main__":
    from common import init_db
    init_db()
    main()
