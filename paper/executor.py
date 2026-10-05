"""Paper executor: Strategy 6 opportunity -> LOCAL fork -> real EVM transaction -> stored result.

For each opportunity (block B, created by transaction T):
  1. If block B-1 is older than the free node keeps state for -> STATE NOT REPRODUCIBLE.
  2. Fork BSC at B-1 (Anvil, 127.0.0.1), then replay - with their original signed bytes - every transaction of
     block B up to T that touched the two pools. This recreates the exact moment the gap appeared.
  3. Check the fork's pool state equals what Strategy 6 reconstructed. Any difference -> STATE NOT REPRODUCIBLE.
  4. Deploy ArbExecutor from the throwaway wallet, give the contract the start token (fake, fork-only),
     call execute(): swap on pool A, swap on pool B, revert unless min-mid-output and min-profit hold.
  5. Read the receipt: status, gas used, Executed event, balance change -> actual paper P&L.
Only one route per (block, transaction, token pair) is executed - the best predicted one; the rest are recorded
as SKIPPED. Paper profit is counted only when the fork transaction actually succeeded.
"""
import json
import queue
import time

from common import Rpc, db, get_logger, heartbeat, mark_started
from config import BSC_RPC, BSC_RPC_CALLS, DEX, PAPER as CFG
from paper import arb
from paper.fork import Fork, RpcFailed, check_paper_mode, load_wallet

log = get_logger("paper_exec")

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_exec (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, block INTEGER, tx_index INTEGER, tx_hash TEXT,
    pair TEXT, route TEXT, buy_dex TEXT, sell_dex TEXT, buy_pool TEXT, sell_pool TEXT, token_in TEXT, token_mid TEXT,
    amount_in REAL, amount_in_usd REAL, pred_mid_out REAL, pred_out REAL, pred_gross_usd REAL, pred_fees_usd REAL,
    pred_gas_usd REAL, pred_net_usd REAL, min_mid_out REAL, min_profit REAL,
    actual_mid_out REAL, actual_out REAL, actual_profit_tokens REAL, actual_gross_usd REAL,
    gas_used INTEGER, gas_price_gwei REAL, actual_gas_usd REAL, actual_net_usd REAL,
    status TEXT, reason TEXT, fork_block INTEGER, replayed_txs INTEGER, contract TEXT, latency_s REAL
);
"""


class PaperExecutor:
    def __init__(self):
        check_paper_mode()
        self.q = queue.Queue(maxsize=CFG["max_queue"])
        self.calls = Rpc(",".join(CFG["fork_rpcs"]))   # executor reads stay off the live engine's nodes
        self.logs = Rpc(BSC_RPC)
        self.pools = None
        self.wallet = None
        self.stats = {"seen": 0, "executed": 0, "reverted": 0, "not_reproducible": 0, "skipped": 0}

    # called from the Strategy 6 engine thread - must be instant and never raise
    def submit(self, opp):
        try:
            self.q.put_nowait(opp)
        except queue.Full:
            log.warning("paper queue full - opportunity at block %s not executed", opp.get("block"))

    def main(self):
        from s4_dex import shared_pools
        conn = db()
        conn.executescript(SCHEMA)
        mark_started(conn, "paper_exec")
        self.pools = shared_pools(self.calls)
        self.wallet = load_wallet()
        log.info("paper executor ready (LOCAL fork only); throwaway wallet %s", self.wallet.address)
        while True:
            batch = [self.q.get()]
            time.sleep(0.3)              # collect the other routes the same transaction opened
            while not self.q.empty():
                batch.append(self.q.get_nowait())
            groups = {}
            for o in batch:
                key = (o["block"], o["tx_index"], o["gap"]["route"].split(" ")[0])
                groups.setdefault(key, []).append(o)
            for items in groups.values():
                items.sort(key=lambda o: -o["gap"]["net_usd"])
                self.stats["seen"] += len(items)
                for o in items[1:]:
                    self.record(conn, o, status="SKIPPED", reason=f"lower-ranked route; executed {items[0]['gap']['route']}")
                    self.stats["skipped"] += 1
                try:
                    self.handle(conn, items[0])
                except Exception as e:
                    log.warning("paper execution error: %s", e)
                    self.record(conn, items[0], status="ERROR", reason=str(e)[:200])
            heartbeat(conn, "paper_exec", f"{self.stats['executed']} executed, {self.stats['reverted']} reverted, "
                                          f"{self.stats['not_reproducible']} not reproducible, "
                                          f"{self.stats['skipped']} skipped")

    # ------------------------------------------------------------------------------------------
    def handle(self, conn, opp):
        g, e = opp["gap"], opp["gap"]["exec"]
        pa, pb = self.pools.pools[e["ia"]], self.pools.pools[e["ib"]]
        blk, txi = opp["block"], opp["tx_index"]
        opp["_start"] = time.time()                                    # executor picks it up
        block = self.calls.call("eth_getBlockByNumber", [hex(blk), False])
        opp["_block_ts"] = int(block["timestamp"], 16)                  # when the gap appeared on BSC
        head = int(self.calls.call("eth_blockNumber", []), 16)
        if head - (blk - 1) > CFG["max_state_age_blocks"]:
            self.stats["not_reproducible"] += 1
            return self.record(conn, opp, status="STATE NOT REPRODUCIBLE",
                               reason=f"block {blk - 1} is {head - blk + 1} blocks old; free node keeps ~128")
        # transactions of block B (up to T) that touched either pool, in order
        # EVERY transaction of block B up to T, in original order: bots often refuse to run outside their exact
        # block, and later transactions can depend on earlier ones that never touched our pools
        hashes = block["transactions"][:txi + 1]
        raws = self.calls.batch([("eth_getRawTransactionByHash", [h]) for h in hashes])
        if any(not r for r in raws):
            self.stats["not_reproducible"] += 1
            return self.record(conn, opp, status="STATE NOT REPRODUCIBLE", reason="raw transaction unavailable")
        gas_price = int(self.calls.call("eth_gasPrice", []), 16)

        with Fork(block=blk - 1) as fork:
            # rebuild block B itself: same timestamp, same block producer, transactions in arrival order
            fork.rpc("evm_setAutomine", [False])
            fork.rpc("evm_setNextBlockTimestamp", [int(block["timestamp"], 16)])
            fork.rpc("anvil_setCoinbase", [block["miner"]])
            fork.prepare_block_building()
            sent = []
            for ti, raw in enumerate(raws):
                try:
                    sent.append(fork.send_raw(raw))
                except RpcFailed as err:
                    self.stats["not_reproducible"] += 1
                    return self.record(conn, opp, status="STATE NOT REPRODUCIBLE", fork_block=blk - 1,
                                       replayed=ti, reason=f"replay of tx {ti} rejected: {err}"[:200])
            try:
                fork.rpc("evm_mine", [])
                fork.rpc("evm_setAutomine", [True])
                rc = fork.receipt(sent[-1])
            except RpcFailed as err:   # e.g. the free node already dropped block B-1's state mid-replay
                self.stats["not_reproducible"] += 1
                return self.record(conn, opp, status="STATE NOT REPRODUCIBLE", fork_block=blk - 1,
                                   replayed=len(sent), reason=f"replaying block failed: {err}"[:200])
            if int(rc["status"], 16) != 1:
                self.stats["not_reproducible"] += 1
                return self.record(conn, opp, status="STATE NOT REPRODUCIBLE", fork_block=blk - 1,
                                   replayed=len(sent), reason=f"gap-creating tx {txi} reverted on the fork")
            txs = sent
            diff = self.state_diff(fork, pa, e["state_a"]) or self.state_diff(fork, pb, e["state_b"])
            if diff:
                self.stats["not_reproducible"] += 1
                return self.record(conn, opp, status="STATE NOT REPRODUCIBLE", fork_block=blk - 1,
                                   replayed=len(txs), reason=diff)
            return self.execute_on_fork(conn, opp, fork, gas_price, blk - 1, len(txs))

    def state_diff(self, fork, pool, expected):
        """'' if the fork's pool state equals Strategy 6's reconstruction, else a description."""
        dec = self.pools.dec
        if pool["kind"] == "v2":
            r0, r1 = arb.v2_reserves(fork, pool["pair"])
            got = {pool["t0"]: r0 / 10 ** dec[pool["t0"]], pool["t1"]: r1 / 10 ** dec[pool["t1"]]}
            bad = [t for t in got if abs(got[t] / expected["r"][t] - 1) > 1e-9]
            return f"{pool['dex']} reserves differ ({bad})" if bad else ""
        sqrt_x96, tick, liq = arb.v3_slot0(fork, pool["pair"])
        if abs(sqrt_x96 / 2 ** 96 / expected["sqrt"] - 1) > 1e-9 or tick != expected["tick"] \
                or abs(liq - expected["L"]) > max(1.0, expected["L"] * 1e-9):
            return f"{pool['dex']} price/liquidity differ from Strategy 6 state"
        return ""

    def execute_on_fork(self, conn, opp, fork, gas_price, fork_block, replayed):
        g, e = opp["gap"], opp["gap"]["exec"]
        pa, pb = self.pools.pools[e["ia"]], self.pools.pools[e["ib"]]
        dec, tok = self.pools.dec, {k: v.lower() for k, v in DEX["tokens"].items()}
        x, y = e["x"], e["y"]
        amount_in = int(e["amount_in"] * 10 ** dec[x])
        min_mid = int(e["mid_out"] * (1 - CFG["slippage_bps"] / 10000) * 10 ** dec[y])
        gas_cost_x = e["gas_usd"] / e["x_usd"] if CFG["min_profit"] == "gas" else float(CFG["min_profit"])
        min_profit = int(gas_cost_x * 10 ** dec[x])

        fork.set_native(self.wallet.address, 10 * 10 ** 18)                  # fake BNB, fork only
        contract = arb.deploy(fork, self.wallet, gas_price)
        arb.fund_token(fork, tok[x], contract, amount_in)                    # fake start token, fork only
        before = arb.balance_of(fork, tok[x], contract)
        data = arb.execute_data(tok[x], amount_in, arb.leg(pa), arb.leg(pb), min_mid, min_profit)
        gas_limit = fork.estimate_gas(self.wallet.address, contract, data) or CFG["gas_limit"]
        opp["_sent"] = time.time()                                      # our (fork) transaction leaves
        rc = fork.send(self.wallet, contract, data, gas_limit, gas_price)
        gas_used = int(rc["gasUsed"], 16)
        gas_usd = gas_used * gas_price / 1e18 * e["bnb_usd"]
        common = dict(fork_block=fork_block, replayed=replayed, contract=contract, gas_used=gas_used,
                      gas_price_gwei=gas_price / 1e9, actual_gas_usd=gas_usd, min_mid_out=min_mid / 10 ** dec[y],
                      min_profit=min_profit / 10 ** dec[x])
        if int(rc["status"], 16) == 1:
            ev = arb.parse_executed(rc, contract)
            after = arb.balance_of(fork, tok[x], contract)
            profit = (after - before) / 10 ** dec[x]
            self.stats["executed"] += 1
            return self.record(conn, opp, status="EXECUTED", actual_mid_out=ev[1] / 10 ** dec[y] if ev else None,
                               actual_out=ev[2] / 10 ** dec[x] if ev else None, actual_profit_tokens=profit,
                               actual_gross_usd=profit * e["x_usd"],
                               actual_net_usd=profit * e["x_usd"] - gas_usd, **common)
        self.stats["reverted"] += 1
        reason = ("out of gas" if gas_used >= gas_limit
                  else arb.revert_reason(fork, self.wallet.address, contract, data))
        return self.record(conn, opp, status="REVERTED", reason=reason, actual_net_usd=-gas_usd, **common)

    # ------------------------------------------------------------------------------------------
    def record(self, conn, opp, status, reason="", fork_block=None, replayed=None, contract=None, **actual):
        g, e = opp["gap"], opp["gap"]["exec"]
        pa, pb = self.pools.pools[e["ia"]], self.pools.pools[e["ib"]]
        cols = dict(ts=time.time(), block=opp["block"], tx_index=opp["tx_index"], tx_hash=opp["tx_hash"],
                    pair=f"{e['y']}/{e['x']}", route=g["route"], buy_dex=pa["dex"], sell_dex=pb["dex"],
                    buy_pool=pa["pair"], sell_pool=pb["pair"], token_in=e["x"], token_mid=e["y"],
                    amount_in=e["amount_in"], amount_in_usd=g["input_usd"], pred_mid_out=e["mid_out"],
                    pred_out=e["amount_out"], pred_gross_usd=g["gross_usd"], pred_fees_usd=e["fees_usd"],
                    pred_gas_usd=e["gas_usd"], pred_net_usd=g["net_usd"], status=status, reason=reason,
                    fork_block=fork_block, replayed_txs=replayed, contract=contract,
                    latency_s=time.time() - opp["detected_at"],
                    block_ts=opp.get("_block_ts"),
                    detect_latency_s=opp["detected_at"] - opp["_block_ts"] if opp.get("_block_ts") else None,
                    queue_s=opp["_start"] - opp["detected_at"] if opp.get("_start") else None,
                    exec_latency_s=opp["_sent"] - opp["detected_at"] if opp.get("_sent") else None, **actual)
        conn.execute(f"INSERT INTO paper_exec ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     list(cols.values()))
        conn.commit()
        log.info("PAPER %s %s block %d tx %d: predicted net $%.4f -> actual net %s %s", status, g["route"],
                 opp["block"], opp["tx_index"], g["net_usd"],
                 f"${actual['actual_net_usd']:.4f}" if actual.get("actual_net_usd") is not None else "-",
                 reason[:120])
