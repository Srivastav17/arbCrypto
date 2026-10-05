"""Live / shadow executor: Strategy 6 opportunity -> risk gate -> signed execute() -> bundle (LIVE only).

PAPER : not started.
SHADOW: every opportunity is run through the full risk gate; if the contract and executor key are configured a real
        ArbExecutorV2.execute() transaction is built and SIGNED, but never sent. Everything is recorded in live_trades.
LIVE  : the same, and a trade that passes every check is sent as a backrun bundle to the builder endpoint the
        pending trade came from (BlockRazor: the same regional domain as the stream).

The trade can never lose more than gas + bid: minProfit passed to the contract = gas + builder bid + the minimum net
profit (in the start token), so the contract reverts - and the builder drops the bundle - if the real profit is less.
"""
import queue
import time

from eth_abi import decode, encode
from eth_utils import to_checksum_address

from common import Rpc, db, get_logger, heartbeat, mark_started, selector, topic
from config import BSC_RPC_CALLS, DEX, TRADING as CFG
from live import builders, risk
from paper import arb

log = get_logger("live_exec")

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, mode TEXT, block INTEGER, tx_index INTEGER, trigger_hash TEXT,
    route TEXT, token_in TEXT, amount_in REAL, trade_usd REAL, gross_usd REAL, gas_usd REAL, bid_usd REAL,
    net_after_bid_usd REAL, bnb_usd REAL, min_profit_tokens REAL, max_block INTEGER, age_s REAL,
    would_trade INTEGER, sent INTEGER, status TEXT, reasons TEXT, signed_tx_hash TEXT, bundle_ids TEXT,
    actual_net_usd REAL
);
CREATE INDEX IF NOT EXISTS ix_live_ts ON live_trades (ts);
"""

BID = "(address,address,uint256,uint256)"     # target (proxyBid contract), refundAddress, refundCfg, value (wei)
NO_BID = ("0x" + "0" * 40, "0x" + "0" * 40, 0, 0)
EXECUTE_V2 = selector(f"execute(address,uint256,{arb.LEG},{arb.LEG},uint256,uint256,{BID})")
EXECUTED_V2 = topic("Executed(address,uint256,address,uint256,uint256)")
FLASH_V2_DEXES = {"pancake_v2"}   # v2 pairs whose flash callback (pancakeCall) the contract implements


def execute_v2_data(token_in, amount_in, leg_a, leg_b, min_profit, max_block, bid=NO_BID):
    return EXECUTE_V2 + encode(["address", "uint256", arb.LEG, arb.LEG, "uint256", "uint256", BID],
                               [token_in, int(amount_in), leg_a, leg_b, int(min_profit), int(max_block),
                                bid]).hex()


def parse_executed_v2(receipt, contract):
    """(amountIn, midToken, midOut, profit) from ArbExecutorV2's Executed event, or None."""
    for lg in receipt.get("logs", []):
        if lg["address"].lower() == contract.lower() and lg["topics"][0] == EXECUTED_V2:
            return decode(["uint256", "address", "uint256", "uint256"], bytes.fromhex(lg["data"][2:]))
    return None


class LiveExecutor:
    def __init__(self):
        self.q = queue.Queue(maxsize=200)
        self.pools = None
        self.wallet = None
        self.builders = builders.configured(CFG["builders"], CFG["builder_token"])
        self.nonce, self.nonce_block = None, -1
        self.stats = {"seen": 0, "would_trade": 0, "sent": 0}

    def submit(self, opp):   # called from the detector thread: instant, never raises
        try:
            self.q.put_nowait(opp)
        except queue.Full:
            log.warning("live queue full - opportunity at block %s dropped", opp.get("block"))

    def setup_missing(self):
        miss = []
        if not CFG["contract"]:
            miss.append("contract (ARB_CONTRACT)")
        if self.wallet is None:
            miss.append("executor key (EXECUTOR_KEYSTORE)")
        if not self.builders:
            miss.append("builder adapter")
        return miss

    def main(self):
        from s4_dex import shared_pools
        conn = db()
        conn.executescript(SCHEMA)
        mark_started(conn, "live_exec")
        self.rpc = Rpc(BSC_RPC_CALLS)
        self.pools = shared_pools(self.rpc)
        if CFG["keystore"] and CFG["keystore_password_file"]:
            from live.wallet import load_executor
            try:
                self.wallet = load_executor(CFG["keystore"], CFG["keystore_password_file"])
            except Exception as e:
                log.warning("executor key not loaded: %s", type(e).__name__)   # never log key material
        log.info("live executor started in %s mode (enabled=%s); missing: %s", CFG["mode"], CFG["enabled"],
                 ", ".join(self.setup_missing()) or "nothing")
        while True:
            try:
                opp = self.q.get(timeout=5)
            except queue.Empty:
                opp = None
            try:
                if opp is not None:
                    self.handle(conn, opp)
                self.reconcile(conn)
            except Exception as e:
                log.warning("live executor error: %s", e)
            heartbeat(conn, "live_exec", f"{CFG['mode']}: {self.stats['seen']} seen, "
                                         f"{self.stats['would_trade']} would trade, {self.stats['sent']} sent")

    # ------------------------------------------------------------------------------------------
    def handle(self, conn, opp):
        g, e = opp["gap"], opp["gap"]["exec"]
        pa, pb = self.pools.pools[e["ia"]], self.pools.pools[e["ib"]]
        self.stats["seen"] += 1
        extra = []
        if pa["kind"] == "v2" and pa["dex"] not in FLASH_V2_DEXES:
            extra.append(f"leg A on {pa['dex']} cannot be flash-swapped by the contract")
        d = risk.decide(opp, CFG, time.time(), self.daily_loss(conn), self.failures_in_row(conn),
                        self.setup_missing(), extra)
        self.stats["would_trade"] += d.would_trade

        dec = self.pools.dec
        x = e["x"]
        min_profit_usd = d.numbers["gas_usd"] + d.numbers["bid_usd"] + CFG["min_net_profit_usd"]
        min_profit = int(min_profit_usd / e["x_usd"] * 10 ** dec[x])
        target = opp.get("target_block", opp["block"] + 1)
        max_block = min(target + CFG["deadline_blocks"] - 1, opp.get("max_block", target + CFG["deadline_blocks"]))
        trig = opp.get("trigger") or {}
        bid = NO_BID
        if trig.get("proxy_bid") and e["bnb_usd"]:
            bid_wei = int(min(d.numbers["bid_usd"] / e["bnb_usd"], CFG["max_bid_bnb"]) * 1e18)
            bid = (trig["proxy_bid"], trig["refund_address"], int(trig["refund_cfg"]), bid_wei)
        signed_hash, bundle_ids, status = None, "", "blocked" if not d.would_trade else "would trade"

        if self.wallet is not None and CFG["contract"]:
            data = execute_v2_data(DEX["tokens"][x], int(e["amount_in"] * 10 ** dec[x]), arb.leg(pa), arb.leg(pb),
                                   min_profit, max_block, bid)
            signed = self.wallet.sign_transaction({
                "nonce": self.current_nonce(target) if d.send else 0, "gasPrice": int(CFG["gas_price_gwei"] * 1e9),
                "gas": DEX["gas_units"] * 2, "to": to_checksum_address(CFG["contract"]), "value": 0, "data": data,
                "chainId": CFG["chain_id"]})
            signed_hash = signed.hash.hex()
            if d.send:   # LIVE, enabled, no kill switch, everything configured, trade within every limit
                bundle_ids, status = self.send(opp, signed, max_block, d)

        cols = dict(ts=time.time(), mode=CFG["mode"], block=opp["block"], tx_index=opp["tx_index"],
                    trigger_hash=opp["tx_hash"], route=g["route"], token_in=x, amount_in=e["amount_in"],
                    trade_usd=g["input_usd"], gross_usd=g["gross_usd"], gas_usd=d.numbers["gas_usd"],
                    bid_usd=d.numbers["bid_usd"], net_after_bid_usd=d.numbers["net_after_bid_usd"], bnb_usd=e["bnb_usd"],
                    min_profit_tokens=min_profit / 10 ** dec[x], max_block=max_block, age_s=d.numbers["age_s"],
                    would_trade=int(d.would_trade), sent=int(status == "sent"), status=status,
                    reasons=d.summary(), signed_tx_hash=signed_hash, bundle_ids=bundle_ids)
        conn.execute(f"INSERT INTO live_trades ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     list(cols.values()))
        conn.commit()
        log.info("%s %s %s net after bid $%.4f: %s", CFG["mode"], status.upper(), g["route"],
                 d.numbers["net_after_bid_usd"], d.summary())

    def current_nonce(self, block):
        """Every bundle competing for the same block uses the account's CURRENT nonce (at most one of them lands).
        Re-read once per target block, so a landed trade moves the next bundles to the next nonce."""
        if block != self.nonce_block:
            self.nonce = int(self.rpc.call("eth_getTransactionCount", [self.wallet.address, "latest"]), 16)
            self.nonce_block = block
        return self.nonce

    def send(self, opp, signed, max_block, d):
        """LIVE only. Re-checks the switches right before sending (they can change while the queue waits)."""
        if CFG["mode"] != "LIVE" or not CFG["enabled"] or risk.kill_active(CFG):
            return "", "blocked"
        trig = opp["trigger"]
        raw = "0x" + signed.raw_transaction.hex().removeprefix("0x")
        targets = [b for b in self.builders if b.url == (trig.get("endpoint") or "").rstrip("/")] or self.builders
        ids = []
        for b in targets:
            try:
                ids.append(f"{b.name}:{b.send_backrun(trig['hash'], raw, max_block)}")
            except Exception as e:
                log.warning("builder %s rejected the bundle: %s", b.name, e)
        if ids:
            self.stats["sent"] += 1
            return ",".join(ids), "sent"
        return "", "send failed"

    def reconcile(self, conn):
        """After a sent bundle's deadline: did our transaction land, and what did it really make?
        not included = lost the race (costs nothing); landed = profit from the Executed event minus gas and bid;
        failed = landed but reverted or lost money (should be impossible with bundles - counts towards the kill switch)."""
        rows = conn.execute("SELECT id, signed_tx_hash, max_block, trade_usd, amount_in, bid_usd, bnb_usd, token_in "
                            "FROM live_trades WHERE status='sent'").fetchall()
        if not rows:
            return
        head = int(self.rpc.call("eth_blockNumber", []), 16)
        for r in rows:
            if head <= r["max_block"] + 2:
                continue
            rc = self.rpc.call("eth_getTransactionReceipt", [r["signed_tx_hash"]])
            if not rc:
                status, net = "not included", None
            else:
                ev = parse_executed_v2(rc, CFG["contract"]) if int(rc["status"], 16) == 1 else None
                x_usd = r["trade_usd"] / r["amount_in"] if r["amount_in"] else 0
                gas_usd = int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice", "0x0"), 16) / 1e18 * r["bnb_usd"]
                profit = ev[3] / 10 ** self.pools.dec[r["token_in"]] * x_usd if ev else 0.0
                net = profit - gas_usd - (r["bid_usd"] if ev else 0.0)
                status = "landed" if ev and net >= 0 else "failed"
            conn.execute("UPDATE live_trades SET status=?, actual_net_usd=? WHERE id=?", (status, net, r["id"]))
            conn.commit()
            log.info("RECONCILE trade %d: %s%s", r["id"], status, f" net ${net:.4f}" if net is not None else "")

    # ---- limits read from what actually happened ----
    @staticmethod
    def daily_loss(conn):
        start = time.time() - time.time() % 86400            # since 00:00 UTC
        r = conn.execute("SELECT COALESCE(-SUM(actual_net_usd), 0) FROM live_trades "
                         "WHERE ts>=? AND actual_net_usd < 0", (start,)).fetchone()[0]
        return max(r, 0.0)

    @staticmethod
    def failures_in_row(conn):
        n = 0
        for (status,) in conn.execute("SELECT status FROM live_trades WHERE sent=1 OR status='send failed' "
                                      "ORDER BY id DESC LIMIT 50"):
            if status in ("failed", "send failed"):
                n += 1
            else:
                break
        if n >= CFG["max_consecutive_failures"] and not risk.kill_active(CFG):
            risk.engage_kill(CFG, f"{n} failed sends in a row")
            log.warning("KILL SWITCH engaged: %d failed sends in a row", n)
        return n
