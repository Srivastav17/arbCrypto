"""Execution check of the EXACT transaction LIVE would send, on a local fork (Anvil, 127.0.0.1, fake funds only).

For every plan with a signed transaction, the same raw bytes are executed on a fork placed where LIVE would place
them - directly behind the transaction that opened the gap (a backrun):
  post-block opportunity: fork at block B-1, replay block B's transactions up to the trigger with their original
                          signed bytes, add OUR raw transaction, mine them as one block.
  pending opportunity:    fork at the head, apply the pending trade's storage changes (BlockRazor stream with
                          ?state=true) - or replay it when the stream disclosed its from/to/calldata - then add OUR
                          raw transaction and mine.
The receipt shows whether LIVE's transaction would succeed or revert, its gas, and its real profit (Executed event).

Contract on the fork:
  deployed on mainnet -> the real contract, real owner settings, real BNB float are used unchanged.
  not deployed yet    -> it is deployed at ARB_CONTRACT (the address `python -m live.deploy plan` predicts) from the
                         executor's address, and the owner settings are applied with the SAME calldata
                         live/deploy.py prints for the cold wallet. Recorded as an assumption on every result.
Anything the fork had to supply that mainnet lacks (executor BNB for gas, contract BNB for the bid) is recorded as a
finding - it would make the LIVE transaction fail.
This is an audit: it never influences the trade decision, and it can never broadcast (paper/fork.py + live/broadcast).
"""
import queue
import threading
import time

from eth_abi import encode
from eth_utils import keccak, to_checksum_address

import s4_dex as s4
from common import Rpc, db, get_logger
from config import DEX, PAPER, TRADING as CFG
from live import deploy
from live.executor import parse_executed_v2
from paper import arb
from paper.fork import Fork, RpcFailed

log = get_logger("live_sim")
PORT = 8549                     # paper executor 8546, tests 8547, diagnostics 8548
PLACEHOLDER_OWNER = "0x000000000000000000000000000000000000dEaD"
SWAP_TOPICS = {s4.SYNC, s4.UNI_SWAP, s4.PCS_SWAP}
WBNB = DEX["tokens"]["WBNB"].lower()
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a116628f55a4df523b3ef"


def create_address(sender, nonce):
    """Address of a contract deployed by `sender` with `nonce` (CREATE)."""
    def rlp_int(n):
        if n == 0:
            return b"\x80"
        b = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return b if (len(b) == 1 and b[0] < 0x80) else bytes([0x80 + len(b)]) + b
    a = bytes.fromhex(sender[2:].lower())
    body = bytes([0x80 + 20]) + a + rlp_int(nonce)
    return to_checksum_address(keccak(bytes([0xc0 + len(body)]) + body)[12:])


class Simulator:
    def __init__(self, pools):
        self.pools = pools
        self.q = queue.Queue(maxsize=100)
        self.rpc = Rpc(",".join(PAPER["fork_rpcs"]))   # read-only fork sources, off the detector's nodes

    def start(self):
        if not PAPER.get("anvil"):
            raise RuntimeError("anvil not configured")
        threading.Thread(target=self.run, daemon=True, name="live_sim").start()

    def submit_landing(self, row_id, plan, block, tx_index):
        """Replay the block where the trigger REALLY landed, up to and including the trigger, then OUR exact signed
        transaction right behind it: the true answer to 'would the bundle have worked'."""
        try:
            self.q.put_nowait(("landing", row_id, plan, {"block": block, "tx_index": tx_index}))
        except queue.Full:
            log.warning("simulation queue full - landing check %s skipped", plan["opp_id"])

    def submit_rival(self, row_id, plan, block, tx_index, tx_hash):
        """Trace the transaction that took the gap: what did it pay the builders, and did our bid beat it?"""
        try:
            self.q.put_nowait(("rival", row_id, plan, {"block": block, "tx_index": tx_index, "hash": tx_hash}))
        except queue.Full:
            log.warning("simulation queue full - competitor check %s skipped", plan["opp_id"])

    def submit(self, row_id, plan, opp):
        try:
            self.q.put_nowait(("ready", row_id, plan, opp))
        except queue.Full:
            log.warning("simulation queue full - plan %s not simulated", plan["opp_id"])

    def run(self):
        conn = db()
        while True:
            kind, row_id, plan, opp = self.q.get()
            t0 = time.time()
            if kind == "rival":
                try:
                    res = self.rival(plan, opp)
                except Exception as e:
                    res = {"status": "ERROR", "reason": str(e)[:200]}
                conn.execute("UPDATE live_trades SET rival_status=?, rival_reason=?, rival_pay_bnb=?, rival_kept_bnb=?, "
                             "our_bid_bnb=?, outbid=? WHERE id=?",
                             (res["status"], res.get("reason", ""), res.get("pay"), res.get("kept"),
                              plan["bid"][3] / 1e18 + plan["gas_usd"] / plan["bnb_usd"], res.get("outbid"), row_id))
                conn.commit()
                log.info("RIVAL %s %s: %s %s", plan["opp_id"], plan["route"], res["status"], res.get("reason", ""))
                continue
            try:
                if kind == "landing":
                    res = self.simulate(dict(plan, source="post-block", block=opp["block"],
                                             tx_index=opp["tx_index"]), {})
                else:
                    res = self.simulate(plan, opp)
            except Exception as e:
                res = {"status": "ERROR", "reason": str(e)[:200]}
            res["latency"] = time.time() - t0
            col = "land" if kind == "landing" else "sim"
            conn.execute(f"UPDATE live_trades SET {col}_status=?, {col}_reason=?, {col}_gas_used=?, "
                         f"{col}_profit_tokens=?, {col}_net_usd=? WHERE id=?",
                         (res["status"], res.get("reason", ""), res.get("gas_used"), res.get("profit_tokens"),
                          res.get("net_usd"), row_id))
            if kind == "ready":
                conn.execute("UPDATE live_trades SET sim_latency_s=? WHERE id=?", (res["latency"], row_id))
            conn.commit()
            log.info("SIM %s %s: %s %s", plan["opp_id"], plan["route"], res["status"], res.get("reason", ""))

    # ------------------------------------------------------------------------------------------
    def simulate(self, p, opp):
        if not p["raw_tx"]:
            return {"status": "NOT SIMULATED", "reason": "no signed transaction (contract/key not configured)"}
        head = int(self.rpc.call("eth_blockNumber", []), 16)
        if p["source"] == "post-block":
            fork_block = p["block"] - 1
            if head - fork_block > PAPER["max_state_age_blocks"]:
                return {"status": "NOT REPRODUCIBLE", "reason": f"block {fork_block} is {head - fork_block} blocks old"}
            block = self.rpc.call("eth_getBlockByNumber", [hex(p["block"]), False])
            hashes = self.needed_before(p, block["transactions"], notes := [])
            raws = self.rpc.batch([("eth_getRawTransactionByHash", [h]) for h in hashes])
            if any(not r for r in raws):
                return {"status": "NOT REPRODUCIBLE", "reason": "raw transaction unavailable"}
            trigger, ts, coinbase = ("raw", raws), int(block["timestamp"], 16), block["miner"]
        else:
            trig = opp.get("trigger") or {}
            txs = trig.get("txs") or []
            if txs and all(t.get("raw") for t in txs):  # free public mempool: their exact signed transaction(s)
                trigger = ("raw", [t["raw"] for t in txs])
            elif trig.get("state"):                     # storage changes from the paid stream (?state=true)
                trigger = ("state", trig["state"])
            elif txs and all(t.get("from") and t.get("calldata") is not None and t.get("to") for t in txs):
                trigger = ("impersonate", txs)
            else:
                return {"status": "NOT REPRODUCIBLE",
                        "reason": "stream gave neither state changes nor the trigger's from/to/calldata"}
            fork_block, ts, coinbase = p["block"], None, None          # the head when the gap was detected
            if head - fork_block > PAPER["max_state_age_blocks"]:
                return {"status": "NOT REPRODUCIBLE", "reason": f"block {fork_block} is {head - fork_block} blocks old"}
            notes = []
        with self.open_fork(fork_block) as fork:
            fork.rpc("evm_setAutomine", [False])       # everything below lands in ONE block, like the real one
            setup = self.prepare_contract(fork, p, notes)
            self.prepare_balances(fork, p, notes)
            if ts:
                fork.rpc("evm_setNextBlockTimestamp", [ts])
                fork.rpc("anvil_setCoinbase", [coinbase])
            fork.prepare_block_building()
            try:
                if trigger[0] == "raw":
                    for raw in trigger[1]:
                        fork.send_raw(raw)
                elif trigger[0] == "state":                     # the pending trade's effect, slot by slot
                    for addr, slots in trigger[1].items():
                        for slot, val in slots.items():
                            fork.rpc("anvil_setStorageAt", [addr, slot, "0x" + val[2:].rjust(64, "0")])
                else:
                    for t in trigger[1]:
                        fork.rpc("anvil_impersonateAccount", [t["from"]])
                        fork.set_native(t["from"], 10 ** 21)
                        fork.send_tx({"from": t["from"], "to": t["to"], "data": t["calldata"],
                                      "value": t.get("value") or "0x0", "gas": hex(3_000_000)})
                ours = fork.send_raw(p["raw_tx"])                # the EXACT bytes LIVE would send
                fork.rpc("evm_mine", [])
                fork.rpc("evm_setAutomine", [True])
                for desc, h in setup:
                    if int(fork.receipt(h, timeout=5)["status"], 16) != 1:
                        raise RuntimeError(f"owner call failed on the fork: {desc}")
                rc = fork.receipt(ours, timeout=5)
            except RpcFailed as e:
                return {"status": "NOT REPRODUCIBLE", "reason": f"replay failed: {e}"[:200]}
            except RuntimeError as e:
                if "no receipt" not in str(e):
                    raise
                left = fork.rpc("txpool_status", [])
                try:                                    # which ones, and their gas price - to find the cause
                    pend = fork.rpc("txpool_inspect", []).get("pending", {})
                    what = "; ".join(f"{a[:8]}#{int(n)}: {v[:60]}" for a, d in pend.items() for n, v in d.items())[:240]
                except Exception:
                    what = ""
                return {"status": "NOT REPRODUCIBLE", "reason": f"the fork left {int(left['pending'], 16)} "
                                                                f"transaction(s) unmined: {what}"}
            gas_used = int(rc["gasUsed"], 16)
            gas_usd = gas_used * p["gas_price_wei"] / 1e18 * p["bnb_usd"]
            if int(rc["status"], 16) == 1:
                ev = parse_executed_v2(rc, p["contract"])
                profit = ev[3] / 10 ** self.pools.dec[p["token_in"]] if ev else 0.0
                bid_usd = p["bid"][3] / 1e18 * p["bnb_usd"]
                return {"status": "SUCCEEDED", "reason": "; ".join(notes), "gas_used": gas_used,
                        "profit_tokens": profit, "net_usd": profit * p["x_usd"] - gas_usd - bid_usd}
            if gas_used >= p["gas_limit"] * 0.95:      # nested calls only get 63/64 of what is left
                why = f"out of gas: used {gas_used:,} of the {p['gas_limit']:,} limit"
            else:
                why = arb.revert_reason(fork, p["executor"], p["contract"], p["calldata"])
            return {"status": "REVERTED", "reason": "; ".join([why] + notes), "gas_used": gas_used,
                    "net_usd": -gas_usd}

    def rival(self, p, at):
        """Replay the block up to the transaction that took the gap, trace it on the fork, and sum the BNB it paid
        to third parties (the builders' payment addresses): not to itself, its contract, WBNB (wrapping) or any
        contract whose events it touched (pools, tokens). Our bid wins only if it is larger."""
        head = int(self.rpc.call("eth_blockNumber", []), 16)
        if head - (at["block"] - 1) > PAPER["max_state_age_blocks"]:
            return {"status": "NOT REPRODUCIBLE", "reason": f"block {at['block'] - 1} is {head - at['block'] + 1} blocks old"}
        block = self.rpc.call("eth_getBlockByNumber", [hex(at["block"]), False])
        notes = []
        hashes = self.needed_before(dict(p, block=at["block"], tx_index=at["tx_index"]), block["transactions"], notes)
        raws = self.rpc.batch([("eth_getRawTransactionByHash", [h]) for h in hashes])
        if any(not r for r in raws):
            return {"status": "NOT REPRODUCIBLE", "reason": "raw transaction unavailable"}
        with self.open_fork(at["block"] - 1) as fork:
            fork.rpc("evm_setAutomine", [False])
            fork.rpc("evm_setNextBlockTimestamp", [int(block["timestamp"], 16)])
            fork.rpc("anvil_setCoinbase", [block["miner"]])
            fork.prepare_block_building()
            try:
                sent = [fork.send_raw(r) for r in raws]
                fork.rpc("evm_mine", [])
                fork.rpc("evm_setAutomine", [True])
                rc = fork.receipt(sent[-1], timeout=5)
                trace = fork.rpc("debug_traceTransaction", [sent[-1], {"tracer": "callTracer"}])
            except (RpcFailed, RuntimeError) as e:
                return {"status": "NOT REPRODUCIBLE", "reason": f"replay failed: {e}"[:200]}
        if int(rc["status"], 16) != 1:
            return {"status": "NOT REPRODUCIBLE", "reason": "its transaction reverted on the fork"}
        own = {trace["from"].lower(), (trace.get("to") or "").lower()}
        skip = own | {WBNB} | {lg["address"].lower() for lg in rc["logs"]}
        moves = []

        def walk(c):
            v = int(c.get("value") or "0x0", 16)
            if v and c is not trace:
                moves.append(((c.get("to") or "").lower(), v / 1e18))
            for x in c.get("calls") or []:
                walk(x)
        walk(trace)
        miner = block["miner"].lower()
        wbnb_tip = sum(int(lg["data"], 16) / 1e18 for lg in rc["logs"]          # WBNB sent to the builder itself
                       if lg["address"].lower() == WBNB and len(lg["topics"]) == 3 and lg["topics"][0] == TRANSFER
                       and "0x" + lg["topics"][2][26:] == miner)
        gas_fee = int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice") or "0x0", 16) / 1e18   # goes to the builder
        pay = sum(v for to, v in moves if to not in skip) + wbnb_tip + gas_fee
        kept = sum(v for to, v in moves if to in own)
        ours = p["bid"][3] / 1e18 + p["gas_usd"] / p["bnb_usd"]       # our bid + our gas fee, both to the builder
        to = sorted({to[:10] for to, v in moves if to not in skip})
        return {"status": "TRACED", "pay": pay, "kept": kept, "outbid": int(ours > pay),
                "reason": f"paid {pay:.6f} BNB to {', '.join(to) or 'nobody'} (incl. gas {gas_fee:.6f}, WBNB "
                          f"{wbnb_tip:.6f}; kept {kept:.6f}); our bid "
                          f"{ours:.6f} -> {'we bid more' if ours > pay else 'it bid more'}; {'; '.join(notes)}"[:250]}

    def needed_before(self, p, txs, notes):
        """The block's transactions up to the trigger that the replay needs: those that touched our two pools or any
        pool on the trigger's own path (any event from, or naming, that address), those from the trigger's sender
        (its nonce), and the trigger. Everything else cannot change our result, and replaying it costs ~2 s per
        transaction of one-by-one state fetches - longer than the ~58 s free nodes keep a block's state."""
        idx = p["tx_index"]
        try:
            rcs = {r["transactionHash"].lower(): r for r in self.rpc.call("eth_getBlockReceipts", [hex(p["block"])])}
            trig = rcs[txs[idx].lower()]
        except Exception as e:
            notes.append(f"all {idx} earlier transactions replayed (block receipts unavailable: {str(e)[:60]})")
            return txs[:idx + 1]
        pools = {p["buy_pool"].lower(), p["sell_pool"].lower()} | {
            lg["address"].lower() for lg in trig["logs"] if lg["topics"] and lg["topics"][0] in SWAP_TOPICS}
        padded = {"0x" + "0" * 24 + a[2:] for a in pools}
        keep = [h for h in txs[:idx] if (r := rcs.get(h.lower())) is None or r["from"].lower() == trig["from"].lower()
                or any(lg["address"].lower() in pools or any(t.lower() in padded for t in lg["topics"][1:])
                       for lg in r["logs"])]
        notes.append(f"replayed {len(keep)} of the {idx} earlier transactions (only those touching our pools, the "
                     f"trigger's pools or its sender)")
        return keep + [txs[idx]]

    @staticmethod
    def open_fork(block, attempts=3):
        """A fork at `block`; a slow or refusing source node is retried with the next source (Fork rotates)."""
        err = None
        for _ in range(attempts):
            try:
                return Fork(block=block, port=PORT)
            except RuntimeError as e:
                err = e
                time.sleep(1)
        raise RuntimeError(f"fork could not start after {attempts} attempts ({err})")

    def prepare_contract(self, fork, p, notes):
        """Real deployed contract: nothing to do. Not deployed: install the contract at ARB_CONTRACT WITHOUT a
        transaction (no block is mined, the executor's nonce is not used), then queue the owner's set-up calls -
        the same calldata live/deploy.py prints - in the pending block, ahead of the trigger and our transaction.
        Returns [(description, tx hash)] to verify after the block is mined."""
        contract, executor = p["contract"], p["executor"]
        if fork.rpc("eth_getCode", [contract, "latest"]) not in ("0x", "0x0", ""):
            return []                                                 # the real deployed contract
        owner = CFG.get("owner") or PLACEHOLDER_OWNER
        if not any(create_address(executor, n).lower() == contract.lower() for n in range(64)):
            raise RuntimeError(f"ARB_CONTRACT {contract} is not deployed and is not a CREATE address of the executor")
        notes.append("contract not deployed on mainnet: installed on the fork at the predicted address")
        if owner == PLACEHOLDER_OWNER:
            notes.append("ARB_OWNER not set: placeholder owner used on the fork")
        # the constructor's result (runtime code with the owner baked in) without deploying it
        runtime = fork.rpc("eth_call", [{"from": executor, "data": deploy.deploy_data(owner, executor)}, "latest"])
        fork.rpc("anvil_setCode", [contract, runtime])
        fork.rpc("anvil_setStorageAt", [contract, "0x0", "0x" + executor[2:].lower().rjust(64, "0")])  # executor
        got = "0x" + fork.rpc("eth_call", [{"to": contract, "data": "0x" + keccak(b"executor()")[:4].hex()},
                                           "latest"])[-40:]
        if got.lower() != executor.lower():
            raise RuntimeError("could not install the executor role on the fork contract")
        fork.rpc("anvil_impersonateAccount", [owner])
        fork.set_native(owner, 10 ** 18)
        bid_target = p["bid"][0] if int(p["bid"][3]) else deploy.DOC_PROXY_BID
        pools = [to_checksum_address(x["pair"]) for x in self.pools.pools]
        setup = [(desc, fork.send_tx({"from": owner, "to": to, "data": data, "gas": hex(3_000_000)}))
                 for desc, to, data in deploy.owner_calls(contract, pools, to_checksum_address(bid_target),
                                                         int(CFG["max_bid_bnb"] * 1e18))]
        fork.set_native(contract, int(CFG["max_bid_bnb"] * 10 * 1e18))
        notes.append(f"contract BNB float {CFG['max_bid_bnb'] * 10:g} BNB supplied on the fork")
        return setup

    def prepare_balances(self, fork, p, notes):
        executor, need = p["executor"], p["gas_limit"] * p["gas_price_wei"]
        fork.rpc("anvil_setNonce", [executor, hex(p["nonce"])])       # the nonce LIVE used (mainnet value)
        real = int(self.rpc.call("eth_getBalance", [executor, "latest"]), 16)
        if real < need:
            notes.append(f"FINDING: executor has {real / 1e18:.6f} BNB on mainnet, needs {need / 1e18:.6f} for gas "
                         f"- LIVE would fail; BNB supplied on the fork")
            fork.set_native(executor, need * 10)
        if int(p["bid"][3]):
            bal = int(fork.rpc("eth_getBalance", [p["contract"], "latest"]), 16)
            if bal < int(p["bid"][3]):
                notes.append("FINDING: contract BNB float is below the bid - LIVE would revert")
