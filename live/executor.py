"""Strategy 6 production execution path. PAPER and LIVE run the SAME code; only dispatch() differs.

    plan(opp)      mode-independent: risk checks, contract call, real account nonce, signed transaction, and the exact
                   builder HTTP request LIVE would send. The full plan is stored as a LIVE-equivalent execution record.
    dispatch(plan) the ONLY mode-dependent step:
                     PAPER -> records "not sent"; nothing leaves the machine (live/broadcast.py refuses any send)
                     LIVE  -> posts the planned request through the broadcast gate (TRADING_ENABLED, kill switch)
    simulate       (live/simulate.py) executes the SAME signed transaction bytes on a local fork, in PAPER and LIVE,
                   to show whether it would succeed and what it would earn. Audit only - never part of the decision.

The trade can never lose more than gas + bid: minProfit passed to the contract = gas + builder bid + the minimum net
profit (in the start token), so the contract reverts - and the builder drops the bundle - if the real profit is less.
"""
import hashlib
import json
import queue
import time

from eth_abi import decode, encode
from eth_utils import to_checksum_address

from common import Rpc, db, get_logger, heartbeat, mark_started, selector, topic
from config import BSC_RPC_CALLS, DEX, TRADING as CFG
from live import broadcast, builders, risk
from paper import arb

NONCE_EVERY_S = 3   # same in PAPER and LIVE; 1 s doubled the free node's rate-limit errors (shared with the tracker)
CHAIN_EVERY_S = 30  # on-chain setup check (contract code, roles, pause, allow-listed pools, executor BNB)
CHAIN_STALE_S = 120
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
NEW_COLUMNS = (("opp_id", "TEXT"), ("source", "TEXT"), ("dispatch", "TEXT"), ("plan_json", "TEXT"),
               ("sim_status", "TEXT"), ("sim_reason", "TEXT"), ("sim_gas_used", "INTEGER"),
               ("sim_profit_tokens", "REAL"), ("sim_net_usd", "REAL"), ("sim_latency_s", "REAL"),
               ("outcome", "TEXT"), ("outcome_detail", "TEXT"),
               ("land_status", "TEXT"), ("land_reason", "TEXT"), ("land_gas_used", "INTEGER"),
               ("land_profit_tokens", "REAL"), ("land_net_usd", "REAL"),
               # the bot that took the gap: what it paid the builders (traced on a local fork) vs our bid
               ("rival_tx", "TEXT"), ("rival_status", "TEXT"), ("rival_reason", "TEXT"), ("rival_pay_bnb", "REAL"),
               ("rival_kept_bnb", "REAL"), ("our_bid_bnb", "REAL"), ("outbid", "INTEGER"))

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


def gas_for(trade_usd):
    """(gas limit, bid gas units) for a trade of this size. Large trades cross more v3 price levels and need a bigger
    limit; the bid gas units scale with it so the bid share and minProfit's worst case (whole limit) stay the same."""
    if trade_usd > CFG["large_trade_usd"]:
        limit = CFG["gas_limit_large"]
        return limit, int(limit * CFG["bid_gas_units"] / CFG["gas_limit"])
    return CFG["gas_limit"], CFG["bid_gas_units"]


def opp_id(opp):
    key = f"{opp.get('block')}|{opp.get('tx_index')}|{opp.get('tx_hash')}|{opp['gap']['route']}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def redact(req):
    """The builder request with credentials removed (for the stored record)."""
    if not req:
        return req
    out = dict(req, headers={k: ("<redacted>" if k.lower() == "authorization" else v)
                             for k, v in req["headers"].items()})
    return out


class LiveExecutor:
    def __init__(self):
        self.q = queue.Queue(maxsize=200)
        self.pools = None
        self.wallet = None
        self.rpc = None
        self.builders = builders.configured(self.builder_urls(), CFG["builder_token"])
        self.nonce, self.nonce_at = None, 0.0
        self.chain = None                  # last on-chain setup check (chain_check), refreshed off the hot path
        self.observed_at = 0.0
        self.sim = None                    # live.simulate.Simulator, set in main() when anvil is available
        self.stats = {"seen": 0, "would_trade": 0, "sent": 0}

    def submit(self, opp):   # called from the detector thread: instant, never raises
        try:
            self.q.put_nowait(opp)
        except queue.Full:
            log.warning("live queue full - opportunity at block %s dropped", opp.get("block"))

    @staticmethod
    def builder_urls():
        """BUILDER_URLS if set; otherwise BlockRazor at each stream's own domain (bundles must go to the domain the
        pending trade was read from)."""
        if CFG["builders"]:
            return CFG["builders"]
        return [f"blockrazor={u.strip().split('/stream', 1)[0]}" for u in CFG["stream_url"].split(",") if u.strip()]

    def setup_missing(self):
        miss = []
        if not CFG["contract"]:
            miss.append("contract (ARB_CONTRACT)")
        if self.wallet is None:
            miss.append("executor key (EXECUTOR_KEYSTORE)")
        return miss

    def chain_check(self):
        """What mainnet says about the setup - read off the hot path (nonce thread). The contract must be deployed at
        ARB_CONTRACT with this server's key as executor and ARB_OWNER as owner, and not paused."""
        if not CFG["contract"] or self.wallet is None:
            return
        c, me = to_checksum_address(CFG["contract"]), self.wallet.address
        miss, allowed = [], set()
        if self.rpc.call("eth_getCode", [c, "latest"]) in ("0x", "0x0", "", None):
            miss.append(f"contract not deployed at ARB_CONTRACT {c}")
        else:
            word = lambda sig: self.rpc.call("eth_call", [{"to": c, "data": selector(sig)}, "latest"])   # noqa: E731
            if ("0x" + word("executor()")[-40:]).lower() != me.lower():
                miss.append(f"contract executor is not this server's key {me}")
            if CFG["owner"] and ("0x" + word("owner()")[-40:]).lower() != CFG["owner"].lower():
                miss.append(f"contract owner is not ARB_OWNER {CFG['owner']}")
            if int(word("paused()"), 16):
                miss.append("contract is paused")
            pairs = [p["pair"] for p in self.pools.pools]
            res = self.rpc.batch([("eth_call", [{"to": c, "data": selector("allowedPool(address)")
                                                 + encode(["address"], [a]).hex()}, "latest"]) for a in pairs])
            allowed = {a.lower() for a, r in zip(pairs, res) if r and int(r, 16) == 1}
        bal = int(self.rpc.call("eth_getBalance", [me, "latest"]), 16)
        self.chain = {"missing": miss, "allowed": allowed, "balance": bal, "at": time.time()}

    def chain_missing(self, pools, need_wei):
        """Setup problems mainnet would hit for THIS trade (empty = LIVE could send it). Fails closed: no recent
        on-chain check counts as missing."""
        if not CFG["contract"] or self.wallet is None:
            return []                                  # already reported by setup_missing()
        c = self.chain
        if c is None or time.time() - c["at"] > CHAIN_STALE_S:
            return ["recent on-chain setup check"]
        out = list(c["missing"])
        if not out:
            out += [f"allow-listed pool {p['pair']}" for p in pools if p["pair"].lower() not in c["allowed"]]
        if c["balance"] < need_wei:
            out.append(f"executor BNB: has {c['balance'] / 1e18:.6f}, needs {need_wei / 1e18:.6f} (gas limit x price)")
        return out

    @staticmethod
    def migrate(conn):
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(live_trades)")}
        for col, typ in NEW_COLUMNS:
            if col not in cols:
                conn.execute(f"ALTER TABLE live_trades ADD COLUMN {col} {typ}")
        conn.commit()

    def main(self):
        from s4_dex import shared_pools
        conn = db()
        self.migrate(conn)
        mark_started(conn, "live_exec")
        self.rpc = Rpc(BSC_RPC_CALLS)
        self.pools = shared_pools(self.rpc)
        if CFG["keystore"] and CFG["keystore_password_file"]:
            from live.wallet import load_executor
            try:
                self.wallet = load_executor(CFG["keystore"], CFG["keystore_password_file"])
            except Exception as e:
                log.warning("executor key not loaded: %s", type(e).__name__)   # never log key material
        if self.wallet is not None:                    # keep the nonce warm off the hot path
            import threading
            threading.Thread(target=self.nonce_loop, daemon=True, name="nonce").start()
        try:
            from live.simulate import Simulator
            self.sim = Simulator(self.pools)
            self.sim.start()
        except Exception as e:
            log.warning("execution simulation off: %s", e)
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
                if time.time() - self.observed_at >= 2:       # receipt lookups: at most every 2 s, even in bursts
                    self.observed_at = time.time()
                    self.observe(conn)
            except Exception as e:
                log.warning("live executor error: %s", e)
            heartbeat(conn, "live_exec", f"{CFG['mode']}: {self.stats['seen']} seen, "
                                         f"{self.stats['would_trade']} would trade, {self.stats['sent']} sent")

    def cap_size(self, opp):
        """An opportunity whose best size is above max_trade_usd is traded AT the cap instead of rejected: profit is
        concave in size, so below the optimum the largest allowed size is the best one. Re-priced with the same S6
        maths on the state it was detected on. Unchanged if within the cap or not priceable at the cap."""
        g = opp["gap"]
        e = g["exec"]
        cap = CFG["max_trade_usd"]
        if g["input_usd"] <= cap or not e.get("x_usd") or not e.get("state_a") or not e.get("state_b"):
            return opp
        from s4_dex import route_profit
        ia, ib, x, y = e["ia"], e["ib"], e["x"], e["y"]
        amt = cap * 0.999 / e["x_usd"]                   # just under the cap (rounding)
        prof = route_profit(self.pools, ia, e["state_a"], ib, e["state_b"], x, y, amt)
        mid = self.pools.swap(ia, e["state_a"], x, amt)
        if prof is None or mid is None or prof <= 0:
            return opp
        pa, pb = self.pools.pools[ia], self.pools.pools[ib]
        gross = prof * e["x_usd"]
        ex = dict(e, amount_in=amt, mid_out=mid, amount_out=amt + prof,
                  fees_usd=(amt * pa["fee"] + mid * pb["fee"] * self.pools.spot(ib, e["state_b"], y)) * e["x_usd"])
        gap = dict(g, input_usd=amt * e["x_usd"], gross_usd=gross, net_usd=gross - e["gas_usd"], exec=ex)
        return dict(opp, gap=gap, capped_from_usd=g["input_usd"])

    # ------------------------------------------------------------------------------------------ the production path
    def plan(self, conn, opp, now):
        """Everything LIVE does before the final send. Must not depend on TRADING_MODE / TRADING_ENABLED."""
        opp = self.cap_size(opp)
        g, e = opp["gap"], opp["gap"]["exec"]
        pa, pb = self.pools.pools[e["ia"]], self.pools.pools[e["ib"]]
        extra = []
        if pa["kind"] == "v2" and pa["dex"] not in FLASH_V2_DEXES:
            extra.append(f"leg A on {pa['dex']} cannot be flash-swapped by the contract")
        trig = opp.get("trigger") or {}
        builder = builders.for_trigger(trig, self.builders) if trig.get("hash") else None
        setup = self.setup_missing() + (["builder adapter"] if trig.get("hash") and builder is None else [])
        d = risk.decide(opp, CFG, now, self.daily_loss(conn), self.failures_in_row(conn), setup, extra)
        dec, x, y = self.pools.dec, e["x"], e["y"]
        target = opp.get("target_block", opp["block"] + 1)
        window = CFG["public_deadline_blocks"] if trig.get("source") == "public" else CFG["deadline_blocks"]
        max_block = min(target + window - 1, opp.get("max_block", target + window))
        bid, gas_price = NO_BID, int(CFG["gas_price_gwei"] * 1e9)
        gas_limit, bid_gas_units = gas_for(g["input_usd"])
        bid_wei = int(min(d.numbers["bid_usd"] / e["bnb_usd"], CFG["max_bid_bnb"]) * 1e18) if e["bnb_usd"] else 0
        if trig.get("proxy_bid"):                      # paid private stream: bid paid inside the contract (proxyBid)
            bid = (trig["proxy_bid"], trig["refund_address"], int(trig["refund_cfg"]), bid_wei)
        elif trig.get("source") == "public":           # free route: builder paid through our gas price
            # spread the bid over the gas a trade really uses (bid_gas_units): the builder gets ~the planned bid
            gas_price = max(gas_price, bid_wei // bid_gas_units)
        # minProfit covers the MOST this transaction can pay - the whole gas limit at our gas price plus any proxyBid -
        # so a trade that lands can never lose money, whatever gas it uses
        max_paid_usd = (gas_limit * gas_price + bid[3]) / 1e18 * e["bnb_usd"]
        min_profit_usd = max(d.numbers["gas_usd"] + d.numbers["bid_usd"], max_paid_usd) + CFG["min_net_profit_usd"]
        min_profit = int(min_profit_usd / e["x_usd"] * 10 ** dec[x])
        if min_profit_usd > g["gross_usd"] and d.would_trade:    # the contract would revert: never send it
            d.trade_reasons.append(f"minProfit ${min_profit_usd:.3f} > predicted gross ${g['gross_usd']:.3f}")
            d.would_trade = d.send = False
        setup = setup + self.chain_missing((pa, pb), gas_limit * gas_price)
        p = {"strategy": "S6", "opp_id": opp_id(opp), "source": "pending" if trig.get("hash") else "post-block",
             "detected_at": opp["detected_at"], "planned_at": now, "block": opp["block"],
             "tx_index": opp["tx_index"], "trigger_hash": opp["tx_hash"], "target_block": target,
             "max_block": max_block, "route": g["route"], "pair": f"{y}/{x}", "token_in": x, "token_mid": y,
             "trigger_txs": [t.get("hash") for t in (trig.get("txs") or []) if t.get("hash")],
             "direction": f"buy {y} with {x} on {pa['dex']}, sell {y} for {x} on {pb['dex']}",
             "buy_dex": pa["dex"], "buy_pool": pa["pair"], "sell_dex": pb["dex"], "sell_pool": pb["pair"],
             "amount_in": e["amount_in"], "amount_in_raw": int(e["amount_in"] * 10 ** dec[x]),
             "expected_mid_out": e["mid_out"], "expected_amount_out": e["amount_out"],
             "x_usd": e["x_usd"], "bnb_usd": e["bnb_usd"], "trade_usd": g["input_usd"],
             "dex_fees_usd": e.get("fees_usd"), "gas_usd": d.numbers["gas_usd"], "gross_usd": g["gross_usd"],
             "bid_usd": d.numbers["bid_usd"], "net_after_bid_usd": d.numbers["net_after_bid_usd"],
             "min_profit_raw": min_profit, "bid": list(bid), "input_state": {"a": e.get("state_a"),
                                                                             "b": e.get("state_b")},
             "would_trade": d.would_trade, "trade_reasons": d.trade_reasons, "setup_missing": setup,
             "contract": CFG["contract"] or None, "executor": self.wallet.address if self.wallet else None,
             "trigger_source": trig.get("source") if trig.get("hash") else None,
             "bid_method": "proxyBid in contract" if trig.get("proxy_bid") else (
                 "gas price" if trig.get("source") == "public" else None),
             "nonce": None, "gas_price_wei": gas_price, "gas_limit": gas_limit, "max_paid_usd": max_paid_usd,
             "capped_from_usd": opp.get("capped_from_usd"),
             "calldata": None, "raw_tx": None, "tx_hash": None, "builder": None, "request": None}
        if self.wallet is not None and CFG["contract"]:
            p["calldata"] = execute_v2_data(DEX["tokens"][x], p["amount_in_raw"], arb.leg(pa), arb.leg(pb),
                                            min_profit, max_block, bid)
            p["nonce"] = self.current_nonce(target)
            signed = self.wallet.sign_transaction({
                "nonce": p["nonce"], "gasPrice": p["gas_price_wei"], "gas": p["gas_limit"],
                "to": to_checksum_address(CFG["contract"]), "value": 0, "data": p["calldata"],
                "chainId": CFG["chain_id"]})
            p["raw_tx"] = "0x" + signed.raw_transaction.hex().removeprefix("0x")
            p["tx_hash"] = "0x" + signed.hash.hex().removeprefix("0x")
            if builder is not None:
                try:
                    p["builder"], p["_builder"] = builder.name, builder
                    p["_request"] = builder.request(trig, p["raw_tx"], max_block)
                    p["request"] = redact(p["_request"])
                except builders.BuilderError as err:
                    p["setup_missing"] = p["setup_missing"] + [f"builder request: {err}"]
        return p

    def pick_builder(self, trig):
        """The builder a LIVE send would use for this trigger (kept for callers/tests)."""
        return builders.for_trigger(trig, self.builders)

    def dispatch(self, p):
        """The ONLY step that differs between PAPER and LIVE. Returns (dispatch text, status, bundle id)."""
        if not p["would_trade"]:
            return "not sent: trade rejected", "blocked", ""
        if p["setup_missing"] or p.get("_request") is None:
            return "not sent: setup incomplete", "would trade", ""
        ok, why = broadcast.live_allowed()
        if not ok:
            return f"PAPER: would send, not sent ({why})", "would trade", ""
        b = p["_builder"]
        try:
            with broadcast.permit("S6 backrun"):
                bundle_id = b.post(p["_request"])
            self.stats["sent"] += 1
            return "LIVE: sent", "sent", f"{b.name}:{bundle_id}"
        except broadcast.BroadcastRefused as e:
            return f"not sent: {e}", "would trade", ""
        except builders.BuilderError as e:
            # the builder answered and refused the bundle (e.g. the trigger was already mined: "nonce too low" for
            # ITS sender) - nothing reached the chain and nothing was paid: a lost race, not a failed trade, so it
            # does not count towards the kill switch (failures_in_row)
            log.info("builder %s rejected the bundle: %s", b.name, e)
            return f"LIVE: rejected by builder ({str(e)[:80]})", "rejected", ""
        except Exception as e:
            log.warning("builder %s rejected the bundle: %s", b.name, e)
            return f"LIVE: send failed ({str(e)[:80]})", "send failed", ""

    def handle(self, conn, opp):
        self.stats["seen"] += 1
        p = self.plan(conn, opp, time.time())
        self.measure_ready(p, opp)                    # measurement only - same in PAPER and LIVE
        self.stats["would_trade"] += p["would_trade"]
        how, status, bundle_id = self.dispatch(p)
        row_id = self.record(conn, p, how, status, bundle_id)
        if self.sim is not None and p["raw_tx"] and p["source"] == "pending":   # post-block can't be sent live
            self.sim.submit(row_id, p, opp)
        log.info("%s %s %s net after bid $%.4f: %s | %s", CFG["mode"], status.upper(), p["route"],
                 p["net_after_bid_usd"], "; ".join(p["trade_reasons"] + p["setup_missing"]) or "all checks passed",
                 how)

    def measure_ready(self, p, opp):
        """At the moment the transaction is ready to send (signed, request built): timing from the pending trade's
        arrival, and whether the opportunity is STILL open - the same S6 calculation on the latest pool state, and
        the trigger not yet mined."""
        now = time.time()
        arrived = opp.get("arrived_at", opp["detected_at"])
        p.update(arrived_at=arrived, decoded_at=opp.get("decoded_at"), ready_at=now,
                 ms_arrival_to_detect=round((opp["detected_at"] - arrived) * 1000, 1),
                 ms_detect_to_ready=round((now - opp["detected_at"]) * 1000, 1),
                 ms_arrival_to_ready=round((now - arrived) * 1000, 1),
                 still_open_at_ready=None, ready_net_usd=None, trigger_mined_at_ready=None)
        recheck = opp.get("_recheck")
        if recheck is None:
            return
        try:
            net, head = recheck()
            mined = False
            if head > opp.get("detect_head", head) and p.get("trigger_txs"):   # a block passed: did the trigger land?
                mined = bool(self.rpc.call("eth_getTransactionReceipt", [p["trigger_txs"][-1]]))
            p.update(ready_net_usd=net, trigger_mined_at_ready=mined,
                     still_open_at_ready=bool(net is not None and net > 0 and not mined))
        except Exception as e:
            p["ready_check_error"] = str(e)[:120]

    def record(self, conn, p, how, status, bundle_id):
        stored = {k: v for k, v in p.items() if not k.startswith("_")}
        reasons = "; ".join(p["trade_reasons"] + [f"missing {m}" for m in p["setup_missing"]] + [how])
        outcome = None if p["source"] == "pending" else "post-block: gap already mined - cannot be backrun live"
        cols = dict(ts=time.time(), mode=CFG["mode"], block=p["block"], tx_index=p["tx_index"], outcome=outcome,
                    trigger_hash=p["trigger_hash"], route=p["route"], token_in=p["token_in"], amount_in=p["amount_in"],
                    trade_usd=p["trade_usd"], gross_usd=p["gross_usd"], gas_usd=p["gas_usd"], bid_usd=p["bid_usd"],
                    net_after_bid_usd=p["net_after_bid_usd"], bnb_usd=p["bnb_usd"],
                    min_profit_tokens=p["min_profit_raw"] / 10 ** self.pools.dec[p["token_in"]],
                    max_block=p["max_block"], age_s=p["planned_at"] - p["detected_at"],
                    would_trade=int(p["would_trade"]), sent=int(status == "sent"), status=status, reasons=reasons,
                    signed_tx_hash=p["tx_hash"], bundle_ids=bundle_id, opp_id=p["opp_id"], source=p["source"],
                    dispatch=how, plan_json=json.dumps(stored, default=str))
        cur = conn.execute(f"INSERT INTO live_trades ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                           list(cols.values()))
        conn.commit()
        return cur.lastrowid

    def current_nonce(self, block=None):
        """Every bundle uses the account's CURRENT nonce (at most one competing bundle lands). Served from a cache
        that a background thread refreshes every NONCE_EVERY_S - no network call on the hot path; read directly only if
        the cache is older than 3 x NONCE_EVERY_S."""
        if self.nonce is None or time.time() - self.nonce_at > 3 * NONCE_EVERY_S:
            self.refresh_nonce()
        return self.nonce

    def refresh_nonce(self):
        self.nonce = int(self.rpc.call("eth_getTransactionCount", [self.wallet.address, "latest"]), 16)
        self.nonce_at = time.time()

    def nonce_loop(self):
        while True:
            try:
                self.refresh_nonce()
            except Exception as e:
                log.warning("nonce refresh: %s", e)
            if self.chain is None or time.time() - self.chain["at"] >= CHAIN_EVERY_S:
                try:
                    before = self.chain and self.chain["missing"]
                    self.chain_check()
                    if self.chain and self.chain["missing"] != before:      # log changes only
                        log.info("on-chain setup: %s", "; ".join(self.chain["missing"]) or "OK")
                except Exception as e:
                    log.warning("on-chain setup check: %s", e)
            time.sleep(NONCE_EVERY_S)

    def reconcile(self, conn):
        """After a sent bundle's deadline: did our transaction land, and what did it really make?
        not included = lost the race (costs nothing); landed = profit from the Executed event minus gas and bid;
        failed = landed but reverted or lost money (should be impossible with bundles - counts towards the kill switch)."""
        rows = conn.execute("SELECT id, signed_tx_hash, max_block, trade_usd, amount_in, bnb_usd, token_in, plan_json "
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
                # gas_usd is what the receipt really paid - on the free route that already includes the bid (gas
                # price); only a proxyBid paid inside the contract (plan bid value) comes on top
                paid_bid = int((json.loads(r["plan_json"] or "{}").get("bid") or NO_BID)[3]) / 1e18 * r["bnb_usd"]
                net = profit - gas_usd - (paid_bid if ev else 0.0)
                status = "landed" if ev and net >= 0 else "failed"
            conn.execute("UPDATE live_trades SET status=?, actual_net_usd=? WHERE id=?", (status, net, r["id"]))
            conn.commit()
            log.info("RECONCILE trade %d: %s%s", r["id"], status, f" net ${net:.4f}" if net is not None else "")

    def observe(self, conn, limit=20):
        """What happened in the real market to each pending opportunity, once its deadline has passed:
        trigger not included / included and the gap taken by someone else (who, how many transactions later) /
        included and nobody took it / our own transaction won (LIVE). PAPER and LIVE alike."""
        rows = conn.execute("SELECT id, plan_json, max_block, signed_tx_hash FROM live_trades WHERE source='pending' "
                            "AND outcome IS NULL ORDER BY id LIMIT ?", (limit,)).fetchall()
        if not rows:
            return
        head = int(self.rpc.call("eth_blockNumber", []), 16)
        for r in rows:
            p = json.loads(r["plan_json"])
            pools = {p["buy_pool"].lower(), p["sell_pool"].lower()}
            trig = (p.get("trigger_txs") or [p["trigger_hash"]])[-1]
            # as soon as the trigger is mined: the landing replay needs that block's state, which free nodes keep
            # for only ~110 blocks (~50 s) - waiting for the bundle deadline first used up half of it
            rc = self.rpc.call("eth_getTransactionReceipt", [trig]) if trig else None
            if rc and int(rc["blockNumber"], 16) + 3 > head:
                continue                                # the 3 transactions after it may not be visible yet
            if not rc and head <= r["max_block"] + 2:
                continue                                # still pending, deadline not passed
            rival = None
            if not rc:
                outcome, detail = "trigger not included", f"by block {r['max_block']}"
            else:
                blk, idx = int(rc["blockNumber"], 16), int(rc["transactionIndex"], 16)
                txs = self.rpc.call("eth_getBlockByNumber", [hex(blk), False])["transactions"]
                outcome, detail = "trigger included, gap not taken in the next 3 transactions", f"block {blk} tx {idx}"
                for k, h in enumerate(txs[idx + 1:idx + 4], 1):
                    if r["signed_tx_hash"] and h.lower() == r["signed_tx_hash"].lower():
                        outcome, detail = "WON (our transaction)", f"block {blk} tx {idx + k}"
                        break
                    rk = self.rpc.call("eth_getTransactionReceipt", [h])
                    if rk and pools & {lg["address"].lower() for lg in rk.get("logs", [])}:
                        outcome = "taken by another bot"
                        detail = f"block {blk}: trigger tx {idx}, taken {k} tx later by {rk['from']} via {rk['to']}"
                        rival = (idx + k, h)
                        break
            conn.execute("UPDATE live_trades SET outcome=?, outcome_detail=? WHERE id=?", (outcome, detail, r["id"]))
            if rc:
                blk, idx = int(rc["blockNumber"], 16), int(rc["transactionIndex"], 16)
                if blk > p["max_block"]:
                    conn.execute("UPDATE live_trades SET land_status='EXPIRED', land_reason=? WHERE id=?",
                                 (f"trigger landed in block {blk}, our bundle was valid until {p['max_block']}", r["id"]))
                elif self.sim is not None and p.get("raw_tx"):
                    self.sim.submit_landing(r["id"], p, blk, idx)
                if rival and self.sim is not None:     # would our bid have beaten the bot that took it?
                    conn.execute("UPDATE live_trades SET rival_tx=? WHERE id=?", (rival[1], r["id"]))
                    self.sim.submit_rival(r["id"], p, blk, *rival)
            conn.commit()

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
