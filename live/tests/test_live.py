"""Live-layer tests - deterministic, no network, nothing is ever sent.  Run:  python -m live.tests.test_live"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import traceback

os.environ.setdefault("ARB_LOG", "live_tests")   # keep test output out of the production live_exec.log

from eth_abi import encode  # noqa: E402
from eth_account import Account  # noqa: E402

from config import TRADING  # noqa: E402
from live import broadcast, builders, risk  # noqa: E402
from live import executor as lx  # noqa: E402

TMP = tempfile.mkdtemp()


def cfg(**kw):
    c = dict(TRADING, mode="LIVE", enabled=True, max_trade_usd=500, min_net_profit_usd=0.5, max_daily_loss_usd=50,
             max_gas_usd=1.0, builder_bid_share=0.5, max_consecutive_failures=5, max_opportunity_age_s=1.0,
             kill_file=os.path.join(TMP, "KILL"))
    c.update(kw)
    return c


def opp(gross=4.0, gas=0.01, size=300.0, age=0.1, trigger="0x" + "ab" * 32, dex_a="pancake_v3_0.01%"):
    return {"block": 100, "tx_index": 3, "tx_hash": "0xabc", "detected_at": time.time() - age,
            "target_block": 101, "max_block": 101,
            "trigger": {"hash": trigger, "endpoint": "https://jp-bscscutum.blockrazor.xyz",
                        "proxy_bid": "0x" + "55" * 20, "refund_address": "0x" + "66" * 20, "refund_cfg": 10380050}
            if trigger else None,
            "gap": {"route": f"WBNB/USDT buy@{dex_a} sell@uniswap_v3_0.05%", "input_usd": size, "gross_usd": gross,
                    "net_usd": gross - gas,
                    "exec": {"ia": 0, "ib": 1, "x": "USDT", "y": "WBNB", "amount_in": size, "mid_out": size / 600,
                             "amount_out": size + gross, "x_usd": 1.0, "gas_usd": gas, "bnb_usd": 600.0}}}


def ok(c=None, o=None, loss=0.0, fails=0, missing=(), extra=()):
    return risk.decide(o or opp(), c or cfg(), time.time(), loss, fails, list(missing), extra)


# ------------------------------------------------------------------------------------------ risk gate
def t01_defaults_never_send():
    d = risk.decide(opp(), dict(TRADING, kill_file=os.path.join(TMP, "KILL")), time.time(), 0, 0, [])
    assert TRADING["mode"] == "PAPER" and not TRADING["enabled"], "shipped defaults must be PAPER + disabled"
    assert not d.send and "TRADING_ENABLED=false" in d.switch_reasons, d
    return f"shipped config: send=False ({d.summary()})"


def t02_everything_allowed_sends():
    d = ok()
    assert d.send and d.would_trade and not d.switch_reasons and not d.trade_reasons, d.summary()
    return f"net after gas+bid ${d.numbers['net_after_bid_usd']:.2f} -> send"


def t03_each_limit_blocks():
    cases = {"size": ok(o=opp(size=600)), "gas": ok(o=opp(gas=1.5, gross=10)),
             "net after bid": ok(o=opp(gross=1.0)), "age": ok(o=opp(age=3)),
             "daily loss": ok(loss=50), "failures": ok(fails=5), "no trigger": ok(o=opp(trigger=None)),
             "extra": ok(extra=["leg A on biswap cannot be flash-swapped"])}
    for name, d in cases.items():
        assert not d.send and not d.would_trade and d.trade_reasons, (name, d)
    return "; ".join(f"{k}: '{v.trade_reasons[0]}'" for k, v in cases.items())


def t04_switches_block_but_trade_is_judged():
    for c, word in ((cfg(mode="PAPER"), "TRADING_MODE=PAPER"), (cfg(enabled=False), "TRADING_ENABLED=false")):
        d = ok(c=c)
        assert not d.send and d.would_trade and word in d.switch_reasons, d
    d = ok(missing=["builder adapter"])
    assert not d.send and "missing builder adapter" in d.switch_reasons
    return "PAPER / disabled / missing setup: not sent, but would_trade still recorded"


def t05_kill_switch():
    c = cfg()
    risk.engage_kill(c, "test")
    try:
        d = ok(c=c)
        assert not d.send and "kill switch on" in d.switch_reasons, d
    finally:
        os.remove(c["kill_file"])
    assert ok(c=c).send
    return "kill file present -> blocked; removed -> allowed"


def t06_bid_is_counted():
    d = ok(o=opp(gross=1.2, gas=0.01), c=cfg(builder_bid_share=0.5))      # 1.2 - 0.6 bid - 0.01 = 0.59
    assert d.send and abs(d.numbers["net_after_bid_usd"] - 0.59) < 1e-9
    d = ok(o=opp(gross=1.2, gas=0.01), c=cfg(builder_bid_share=0.6))      # 1.2 - 0.72 - 0.01 = 0.47 < 0.5
    assert not d.send
    return "same trade passes at a 50% bid, blocked at 60% (net 0.47 < min 0.50)"


# ------------------------------------------------------------------------------------------ executor
class StubPools:
    dec = {"USDT": 18, "WBNB": 18}
    pools = [{"kind": "v3", "dex": "pancake_v3_0.01%", "pair": "0x" + "11" * 20, "fee": 0.0001},
             {"kind": "v3", "dex": "uniswap_v3_0.05%", "pair": "0x" + "22" * 20, "fee": 0.0005},
             {"kind": "v2", "dex": "biswap", "pair": "0x" + "33" * 20, "fee": 0.002}]


class StubRpc:
    """Mainnet reads the executor makes (account nonce). Any send method still goes through the broadcast gate."""

    def call(self, method, params, **k):
        broadcast.check(method)
        return "0x7"


WALLET = Account.create()


def chain_ok(**kw):
    c = {"missing": [], "allowed": {p["pair"].lower() for p in StubPools.pools}, "balance": 10 ** 18,
         "at": time.time()}
    c.update(kw)
    return c


def executor(mode, enabled, with_key=True, builder_url=None):
    saved = dict(TRADING)
    TRADING.update(mode=mode, enabled=enabled, contract="0x" + "44" * 20, kill_file=os.path.join(TMP, "KILL"),
                   builders=[f"blockrazor={builder_url}"] if builder_url else [], builder_token="tok")
    ex = lx.LiveExecutor()
    ex.pools, ex.rpc = StubPools(), StubRpc()
    ex.wallet = WALLET if with_key else None
    ex.chain = chain_ok()                      # mainnet setup complete (t20 tests the on-chain check itself)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    lx.LiveExecutor.migrate(conn)
    return ex, conn, saved


def restore(saved):
    TRADING.clear()
    TRADING.update(saved)


def t07_paper_builds_everything_never_sends():
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0xbundle"})
    ex, conn, saved = executor("PAPER", True, builder_url=fb.url)
    try:
        o = opp()
        o["trigger"]["endpoint"] = fb.url
        ex.handle(conn, o)
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        plan = json.loads(r["plan_json"])
        assert fb.got == [], "PAPER sent a request to the builder"
        assert r["sent"] == 0 and r["status"] == "would trade" and r["dispatch"].startswith("PAPER: would send"), dict(r)
        assert plan["raw_tx"] and plan["nonce"] == 7 and plan["request"]["json"]["method"] == "eth_sendMevBundle"
        assert plan["request"]["headers"]["Authorization"] == "<redacted>", "credentials stored in the record"
        return (f"PAPER: full plan (nonce 7, signed tx, exact eth_sendMevBundle request) recorded; builder received "
                f"nothing; dispatch '{r['dispatch']}'")
    finally:
        fb.close()
        restore(saved)


def t08_live_without_builder_never_sends():
    ex, conn, saved = executor("LIVE", True)
    try:
        ex.handle(conn, opp())
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["sent"] == 0 and "missing builder adapter" in r["reasons"], dict(r)
        return f"LIVE + enabled but no builder adapter -> '{r['dispatch']}'"
    finally:
        restore(saved)


def t09_non_flash_leg_a_blocked():
    ex, conn, saved = executor("PAPER", True)
    try:
        o = opp()
        o["gap"]["exec"]["ia"] = 2                                     # biswap v2 as leg A
        ex.handle(conn, o)
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["would_trade"] == 0 and "cannot be flash-swapped" in r["reasons"], dict(r)
        return "biswap as leg A -> blocked (contract only flash-swaps PancakeSwap v2 / v3)"
    finally:
        restore(saved)


def t10_min_profit_covers_gas_and_bid():
    ex, conn, saved = executor("PAPER", True)
    try:
        ex.handle(conn, opp(gross=4.0, gas=0.02))
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        plan = json.loads(r["plan_json"])
        planned = 0.02 + 4.0 * TRADING["builder_bid_share"]                      # gas + bid
        worst = TRADING["gas_limit"] * plan["gas_price_wei"] / 1e18 * 600.0 + plan["bid"][3] / 1e18 * 600.0
        need = max(planned, worst) + TRADING["min_net_profit_usd"]
        assert abs(r["min_profit_tokens"] - need) < 1e-6, (r["min_profit_tokens"], need)
        assert abs(plan["max_paid_usd"] - worst) < 1e-9, (plan["max_paid_usd"], worst)
        return (f"on-chain minProfit {r['min_profit_tokens']:.3f} USDT = max(gas + bid, whole gas limit + bid "
                f"${worst:.3f}) + min net")
    finally:
        restore(saved)


class FakeBuilder:
    """Local HTTP server that records eth_sendMevBundle requests (stands in for BlockRazor)."""

    def __init__(self, reply):
        import http.server
        import json as _json
        import threading
        got = self.got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(_json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                got[-1]["_auth"] = self.headers.get("Authorization")
                body = _json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def t11_blockrazor_request_format():
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0x1111"})
    saved = dict(TRADING)
    try:
        b = builders.BlockRazor(fb.url, token="tok")
        req = b.request({"hash": "0x" + "ab" * 32}, "0xf86b", 101)
        assert req["json"]["params"][0] == {"hash": "0x" + "ab" * 32, "txs": ["0xf86b"], "revertingTxHashes": [],
                                            "maxBlockNumber": 101}, req
        try:
            b.post(req)                                                    # no permit -> refused, nothing sent
            raise AssertionError("post() without a permit was not refused")
        except broadcast.BroadcastRefused:
            pass
        assert fb.got == []
        TRADING.update(mode="LIVE", enabled=True, kill_file=os.path.join(TMP, "KILL"))
        with broadcast.permit("test"):
            assert b.post(req) == "0x1111"
        got = fb.got[0]
        assert got["method"] == "eth_sendMevBundle" and got["_auth"] == "Bearer tok", got
    finally:
        fb.close()
        restore(saved)
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "jsonerror": {"code": -38000, "message": "nonce too low"}})
    try:
        TRADING.update(mode="LIVE", enabled=True, kill_file=os.path.join(TMP, "KILL"))
        b = builders.BlockRazor(fb.url)
        with broadcast.permit("test"):
            b.post(b.request({"hash": "0x" + "ab" * 32}, "0xf86b", 101))
        raise AssertionError("an error reply was not raised")
    except builders.BuilderError as e:
        assert "nonce too low" in str(e)
    finally:
        fb.close()
        restore(saved)
    return ("eth_sendMevBundle {hash, txs:[1 raw tx], revertingTxHashes:[], maxBlockNumber} + Bearer auth; "
            "post() refused without a permit; 'jsonerror' replies raise")


def t12_live_end_to_end_with_fake_builder():
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0xbundle"})
    ex, conn, saved = executor("LIVE", True, builder_url=fb.url)
    try:
        o = opp()
        o["trigger"]["endpoint"] = fb.url
        ex.handle(conn, o)
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["sent"] == 1 and r["status"] == "sent" and r["bundle_ids"] == "blockrazor:0xbundle", dict(r)
        raw = fb.got[0]["params"][0]["txs"][0]
        assert Account.recover_transaction(raw).lower() == ex.wallet.address.lower()
        from eth_account._utils.legacy_transactions import Transaction
        t = Transaction.from_bytes(bytes.fromhex(raw[2:]))
        assert t.nonce == 7 and t.gasPrice == int(TRADING["gas_price_gwei"] * 1e9), (t.nonce, t.gasPrice)
        risk.engage_kill(TRADING, "test")                                              # kill switch: nothing sent
        try:
            ex.handle(conn, opp())
        finally:
            os.remove(TRADING["kill_file"])
        assert len(fb.got) == 1, "sent while the kill switch was on"
        return ("LIVE + enabled: signed by the executor (nonce 7) and sent as backrun of the target hash; "
                "kill file present -> nothing sent")
    finally:
        fb.close()
        restore(saved)


def t13_paper_vs_live_equivalence():
    """Same event, same moment: PAPER and LIVE must produce byte-identical plans, and the request LIVE transmits must
    equal the request PAPER recorded. Any difference is a BUG."""
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0xbundle"})
    now = time.time()
    o = opp()
    o["trigger"]["endpoint"] = fb.url
    plans, dispatches = {}, {}
    try:
        for mode, enabled in (("PAPER", False), ("LIVE", False), ("LIVE", True)):
            ex, conn, saved = executor(mode, enabled, builder_url=fb.url)
            try:
                p = ex.plan(conn, dict(o), now)
                plans[(mode, enabled)] = p
                dispatches[(mode, enabled)] = ex.dispatch(p)
            finally:
                restore(saved)
        ref = plans[("PAPER", False)]
        # every recorded field; internal objects ("_...") are compared through the exact request they built
        bad = {k: [f for f in ref if not f.startswith("_") and plans[k][f] != ref[f]]
               + (["_request"] if plans[k]["_request"] != ref["_request"] else []) for k in plans}
        bad = {k: v for k, v in bad.items() if v}
        assert not bad, f"BUG: plan differs between modes in fields {bad}"
        assert len(fb.got) == 1, f"expected exactly one transmission (LIVE+enabled), got {len(fb.got)}"
        sent = {k: v for k, v in fb.got[0].items() if k != "_auth"}
        assert sent == ref["_request"]["json"], "BUG: LIVE transmitted a different request than PAPER recorded"
        assert dispatches[("PAPER", False)][1] == dispatches[("LIVE", False)][1] == "would trade"
        assert dispatches[("LIVE", True)][1] == "sent"
        return (f"{len(ref)} plan fields identical across PAPER / LIVE-disabled / LIVE-enabled (incl. signed tx "
                f"{ref['tx_hash'][:12]}... and builder request); LIVE transmitted exactly PAPER's recorded request; "
                f"only dispatch differs")
    finally:
        fb.close()


def t14_broadcast_guard():
    from common import Rpc
    saved = dict(TRADING)
    try:
        for mode, enabled in (("PAPER", False), ("PAPER", True), ("LIVE", False)):
            TRADING.update(mode=mode, enabled=enabled, kill_file=os.path.join(TMP, "KILL"))
            for m in sorted(broadcast.SEND_METHODS):
                try:
                    Rpc("http://127.0.0.1:9").call(m, ["0x00"], retries=1)   # port 9: any real I/O would error
                    raise AssertionError(f"{m} not refused in {mode}")
                except broadcast.BroadcastRefused:
                    pass
            try:
                with broadcast.permit("test"):
                    pass
                raise AssertionError(f"permit granted in {mode} enabled={enabled}")
            except broadcast.BroadcastRefused:
                pass
        TRADING.update(mode="LIVE", enabled=True)
        risk.engage_kill(TRADING, "test")
        try:
            with broadcast.permit("test"):
                pass
            raise AssertionError("permit granted with the kill switch on")
        except broadcast.BroadcastRefused:
            pass
        finally:
            os.remove(TRADING["kill_file"])
    finally:
        restore(saved)
    return (f"all {len(broadcast.SEND_METHODS)} send methods refused before any network I/O in PAPER, PAPER+enabled "
            f"and LIVE-disabled; no permit in those modes or with the kill switch on")


def t15_only_approved_files_can_send():
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[2]
    allowed = {"live/broadcast.py", "live/builders.py", "live/deploy.py", "paper/fork.py"}
    pat = re.compile("|".join(sorted(broadcast.SEND_METHODS)))
    found = []
    for f in root.rglob("*.py"):
        rel = f.relative_to(root).as_posix()
        if rel.startswith((".venv/", "live/tests/", "paper/tests/")):
            continue
        if pat.search(f.read_text(encoding="utf-8", errors="ignore")):
            found.append(rel)
    extra = set(found) - allowed
    assert not extra, f"send methods used outside the approved files: {sorted(extra)}"
    return f"send methods appear only in {sorted(found)}"


def t16_streams_and_builder_from_config():
    from live import stream
    saved = dict(TRADING)
    try:
        TRADING.update(stream_url="https://jp-bscscutum.blockrazor.xyz/stream, https://us-bscscutum.blockrazor.xyz/stream",
                       stream_state=True, builders=[])
        urls = stream.stream_urls()
        assert urls == ["https://jp-bscscutum.blockrazor.xyz/stream?state=true",
                        "https://us-bscscutum.blockrazor.xyz/stream?state=true"], urls
        assert [stream.endpoint_of(u) for u in urls] == ["https://jp-bscscutum.blockrazor.xyz",
                                                         "https://us-bscscutum.blockrazor.xyz"]
        assert lx.LiveExecutor.builder_urls() == ["blockrazor=https://jp-bscscutum.blockrazor.xyz",
                                                   "blockrazor=https://us-bscscutum.blockrazor.xyz"]
        ex = lx.LiveExecutor()
        assert ex.pick_builder({"endpoint": "https://us-bscscutum.blockrazor.xyz", "hash": "0x1"}).url == \
            "https://us-bscscutum.blockrazor.xyz", "bundle must go to the domain the pending trade came from"
    finally:
        restore(saved)
    return "2 regional streams with ?state=true; builders derived per region; bundle routed to the source region"


def t17_outcome_of_pending_opportunity():
    ex, conn, saved = executor("PAPER", True)
    try:
        buy, other = StubPools.pools[0]["pair"], "0x" + "99" * 20
        chain = {"eth_blockNumber": "0x200", "eth_getTransactionCount": "0x7",
                 ("eth_getTransactionReceipt", "0xtrig"): {"blockNumber": "0x64", "transactionIndex": "0x3"},
                 ("eth_getBlockByNumber", "0x64"): {"transactions": ["0xa", "0xb", "0xc", "0xtrig", "0xother",
                                                                     "0xbot"]},
                 ("eth_getTransactionReceipt", "0xother"): {"from": "0x1", "to": "0x2", "logs": [{"address": other}]},
                 ("eth_getTransactionReceipt", "0xbot"): {"from": "0xb0", "to": "0xc0", "logs": [{"address": buy}]}}
        ex.rpc = type("R", (), {"call": staticmethod(
            lambda m, p, **k: chain[m] if m in chain else chain.get((m, p[0])))})()
        o = opp()
        o["trigger"]["txs"] = [{"hash": "0xtrig"}]
        ex.handle(conn, o)
        ex.observe(conn)
        r = conn.execute("SELECT outcome, outcome_detail FROM live_trades").fetchone()
        assert r["outcome"] == "taken by another bot" and "taken 2 tx later by 0xb0" in r["outcome_detail"], dict(r)
        return f"pending opportunity after its deadline -> '{r['outcome']}' ({r['outcome_detail']})"
    finally:
        restore(saved)


def t18_landing_check_starts_when_trigger_is_mined():
    """Free nodes keep a block's state ~50 s: the landing replay must not wait for the bundle deadline."""
    ex, conn, saved = executor("PAPER", True)
    try:
        chain = {"eth_blockNumber": "0x200", "eth_getTransactionCount": "0x7",
                 ("eth_getBlockByNumber", "0x1ff"): {"transactions": ["0xtrig"]}}
        ex.rpc = type("R", (), {"call": staticmethod(
            lambda m, p, **k: chain[m] if m in chain else chain.get((m, p[0])))})()
        landed = []
        ex.sim = type("S", (), {"submit": lambda *a: None,
                                "submit_landing": lambda self, rid, p, blk, idx: landed.append((blk, idx))})()
        o = opp()
        o["block"], o["target_block"], o["max_block"] = 0x1fe, 0x1ff, 0x1ff + 49    # deadline far ahead
        o["trigger"]["txs"] = [{"hash": "0xtrig"}]
        ex.handle(conn, o)
        ex.observe(conn)
        assert landed == [] and conn.execute("SELECT outcome FROM live_trades").fetchone()[0] is None, \
            "still pending and before the deadline -> nothing yet"
        chain[("eth_getTransactionReceipt", "0xtrig")] = {"blockNumber": "0x1ff", "transactionIndex": "0x0"}
        ex.observe(conn)
        assert landed == [], "mined 1 block ago -> wait until the next transactions are visible"
        chain["eth_blockNumber"] = "0x202"
        ex.observe(conn)
        r = conn.execute("SELECT outcome FROM live_trades").fetchone()
        assert landed == [(0x1ff, 0)] and r[0].startswith("trigger included"), (landed, r[0])
        return "trigger mined 3 blocks ago, deadline still 46 blocks away -> outcome + landing replay queued now"
    finally:
        restore(saved)


def public_opp(gross=4.0, gas=0.01):
    o = opp(gross=gross, gas=gas)
    o["trigger"] = {"hash": "0x" + "cd" * 32, "source": "public", "txs": [{"hash": "0x" + "cd" * 32, "raw": "0x02aa"}]}
    return o


def t19_free_route_pays_the_planned_bid():
    """Free route: the bid is paid through the gas price. At bid_gas_units gas the builder gets the planned bid, and
    minProfit covers paying the WHOLE gas limit at that price - a landed trade can never lose money."""
    ex, conn, saved = executor("PAPER", False)
    try:
        ex.handle(conn, public_opp(gross=4.0))
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        p = json.loads(r["plan_json"])
        bid_wei = int(min(4.0 * TRADING["builder_bid_share"] / 600.0, TRADING["max_bid_bnb"]) * 1e18)
        assert p["bid_method"] == "gas price" and p["bid"][3] == 0, p["bid"]
        assert p["gas_price_wei"] == bid_wei // TRADING["bid_gas_units"], (p["gas_price_wei"], bid_wei)
        paid_at_units = TRADING["bid_gas_units"] * p["gas_price_wei"]
        assert abs(paid_at_units - bid_wei) <= TRADING["bid_gas_units"], "builder does not get the planned bid"
        worst = TRADING["gas_limit"] * p["gas_price_wei"] / 1e18 * 600.0
        assert r["min_profit_tokens"] >= worst + TRADING["min_net_profit_usd"] - 1e-9, (r["min_profit_tokens"], worst)
        assert r["would_trade"] == 1, r["reasons"]
        # gross so small that paying the whole gas limit could exceed it: blocked, the contract would revert anyway
        ex.handle(conn, public_opp(gross=1.4))
        r2 = conn.execute("SELECT * FROM live_trades ORDER BY id DESC").fetchone()
        assert r2["would_trade"] == 0 and "minProfit" in r2["reasons"], r2["reasons"]
        return (f"bid {bid_wei / 1e18:.5f} BNB over {TRADING['bid_gas_units']:,} gas = "
                f"{p['gas_price_wei'] / 1e9:.2f} gwei; minProfit {r['min_profit_tokens']:.3f} covers the whole "
                f"{TRADING['gas_limit']:,} limit (${worst:.3f}) + min net; gross $1.40 -> blocked (would revert)")
    finally:
        restore(saved)


def t20_onchain_setup_check_blocks_live():
    """LIVE never sends unless mainnet confirms the setup: no recent check, contract missing, pool not allow-listed
    or not enough BNB for the gas limit -> 'setup incomplete'. Everything confirmed -> sent."""
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0xbundle"})
    ex, conn, saved = executor("LIVE", True, builder_url=fb.url)
    try:
        cases = {"no check yet": None,
                 "stale check": chain_ok(at=time.time() - 3600),
                 "not deployed": chain_ok(missing=["contract not deployed at ARB_CONTRACT"], allowed=set()),
                 "pool not allow-listed": chain_ok(allowed={"0x" + "22" * 20}),
                 "no BNB": chain_ok(balance=0)}
        for name, state in cases.items():
            ex.chain = state
            o = opp()
            o["trigger"]["endpoint"] = fb.url
            ex.handle(conn, o)
            r = conn.execute("SELECT * FROM live_trades ORDER BY id DESC").fetchone()
            assert r["sent"] == 0 and r["dispatch"] == "not sent: setup incomplete", (name, dict(r))
        assert fb.got == [], "sent with an incomplete on-chain setup"
        ex.chain = chain_ok()
        o = opp()
        o["trigger"]["endpoint"] = fb.url
        ex.handle(conn, o)
        assert len(fb.got) == 1, "not sent although the setup is complete"
        return f"{', '.join(cases)} -> not sent; all confirmed -> sent"
    finally:
        fb.close()
        restore(saved)


def t21_reconcile_counts_the_bid_once():
    """Free route: the receipt's gas fee already includes the bid - reconcile must not subtract it again."""
    ex, conn, saved = executor("LIVE", True)
    try:
        TRADING["contract"] = "0x" + "44" * 20
        profit_wei, gas_used, price = int(1.0e18), 250_000, 4 * 10 ** 9          # profit 1 USDT; fee 0.001 BNB
        data = encode(["uint256", "address", "uint256", "uint256"], [300, "0x" + "55" * 20, 1, profit_wei]).hex()

        class R(StubRpc):
            def call(self, method, params, **k):
                if method == "eth_blockNumber":
                    return hex(1000)
                if method == "eth_getTransactionReceipt":
                    return {"status": "0x1", "gasUsed": hex(gas_used), "effectiveGasPrice": hex(price),
                            "logs": [{"address": TRADING["contract"], "topics": [lx.EXECUTED_V2], "data": "0x" + data}]}
                return super().call(method, params, **k)
        ex.rpc = R()
        plan = {"bid": list(lx.NO_BID)}                                           # free route: no proxyBid value
        conn.execute("INSERT INTO live_trades (status, signed_tx_hash, max_block, trade_usd, amount_in, bid_usd, "
                     "bnb_usd, token_in, plan_json) VALUES ('sent', '0xab', 900, 300, 300, 0.5, 600, 'USDT', ?)",
                     (json.dumps(plan),))
        ex.reconcile(conn)
        r = conn.execute("SELECT status, actual_net_usd FROM live_trades").fetchone()
        want = 1.0 - gas_used * price / 1e18 * 600                                 # 1 - 0.60 = 0.40
        assert r["status"] == "landed" and abs(r["actual_net_usd"] - want) < 1e-9, (dict(r), want)
        return f"profit $1.00 - fee paid $0.60 (gas incl. bid) = ${r['actual_net_usd']:.2f}; bid not subtracted twice"
    finally:
        restore(saved)


def t22_builder_rejection_is_not_a_failure():
    """A builder that answers with an error (e.g. 'nonce too low' for the TRIGGER's sender - it was already mined)
    took nothing on chain: recorded as 'rejected', never counted towards the kill switch."""
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1,
                      "error": {"code": -38000, "message": "nonce too low: address 0x650b971A75064140d68457d838"}})
    ex, conn, saved = executor("LIVE", True, builder_url=fb.url)
    try:
        n = TRADING["max_consecutive_failures"] + 2
        for _ in range(n):
            o = opp()
            o["trigger"]["endpoint"] = fb.url
            ex.handle(conn, o)
        rows = conn.execute("SELECT status, sent, dispatch FROM live_trades").fetchall()
        assert len(fb.got) == n and all(r["status"] == "rejected" and r["sent"] == 0 for r in rows), \
            [dict(r) for r in rows]
        assert ex.failures_in_row(conn) == 0 and not risk.kill_active(TRADING), "rejections tripped the kill switch"
        return f"{n} builder rejections -> status 'rejected', failures in a row 0, kill switch off"
    finally:
        fb.close()
        if risk.kill_active(TRADING):
            os.remove(TRADING["kill_file"])
        restore(saved)


class CPPools(StubPools):
    """StubPools with constant-product pricing, so S6's route_profit can re-price a trade at another size."""

    def swap(self, i, st, tin, amount):
        tout = "WBNB" if tin == "USDT" else "USDT"
        a = amount * (1 - self.pools[i]["fee"])
        return st["r"][tout] * a / (st["r"][tin] + a)

    def spot(self, i, st, tin):
        tout = "WBNB" if tin == "USDT" else "USDT"
        return st["r"][tout] / st["r"][tin]


def big_opp(size):
    """WBNB cheaper on pool 0 (588 USDT) than pool 1 (606 USDT); the best size is far above $500."""
    o = opp(gross=40.0, size=size)
    o["gap"]["exec"].update(state_a={"r": {"USDT": 1_000_000.0, "WBNB": 1_700.0}},
                            state_b={"r": {"USDT": 1_000_000.0, "WBNB": 1_650.0}})
    return o


def t23_oversized_trade_is_capped_not_rejected():
    """Best size above max_trade_usd -> traded at the cap, re-priced with the same maths (not rejected); a large trade
    gets the large gas limit with bid gas units scaled by the same ratio."""
    from s4_dex import route_profit
    ex, conn, saved = executor("PAPER", False)
    try:
        ex.pools = CPPools()
        TRADING.update(max_trade_usd=500)
        p = ex.plan(conn, big_opp(5000.0), time.time())
        e = big_opp(5000.0)["gap"]["exec"]
        want = route_profit(ex.pools, 0, e["state_a"], 1, e["state_b"], "USDT", "WBNB", p["amount_in"])
        assert p["capped_from_usd"] == 5000.0 and 499 <= p["trade_usd"] <= 500, (p["capped_from_usd"], p["trade_usd"])
        assert abs(p["gross_usd"] - want) < 1e-9 and p["would_trade"], (p["gross_usd"], want, p["trade_reasons"])
        assert p["gas_limit"] == TRADING["gas_limit"], p["gas_limit"]
        small = ex.plan(conn, opp(size=300.0), time.time())                         # within the cap: untouched
        assert small["capped_from_usd"] is None and small["trade_usd"] == 300.0
        TRADING.update(max_trade_usd=5000)
        TRADING["contract"] = "0x" + "44" * 20
        big = ex.plan(conn, public_opp(gross=40.0) | {"gap": dict(big_opp(3000.0)["gap"])}, time.time())
        limit, units = lx.gas_for(3000.0)
        assert big["gas_limit"] == TRADING["gas_limit_large"] == limit and big["capped_from_usd"] is None
        assert units == int(limit * TRADING["bid_gas_units"] / TRADING["gas_limit"])
        bid_wei = int(min(big["bid_usd"] / 600.0, TRADING["max_bid_bnb"]) * 1e18)
        assert big["gas_price_wei"] == max(int(TRADING["gas_price_gwei"] * 1e9), bid_wei // units)
        return (f"$5,000 best size -> traded at ${p['trade_usd']:.0f} (gross ${p['gross_usd']:.2f} re-priced, "
                f"would trade); $3,000 trade -> gas limit {limit:,}, bid over {units:,} gas")
    finally:
        restore(saved)


TESTS = [t01_defaults_never_send, t02_everything_allowed_sends, t03_each_limit_blocks,
         t04_switches_block_but_trade_is_judged, t05_kill_switch, t06_bid_is_counted,
         t07_paper_builds_everything_never_sends, t08_live_without_builder_never_sends, t09_non_flash_leg_a_blocked,
         t10_min_profit_covers_gas_and_bid, t11_blockrazor_request_format, t12_live_end_to_end_with_fake_builder,
         t13_paper_vs_live_equivalence, t14_broadcast_guard, t15_only_approved_files_can_send,
         t16_streams_and_builder_from_config, t17_outcome_of_pending_opportunity,
         t18_landing_check_starts_when_trigger_is_mined, t19_free_route_pays_the_planned_bid,
         t20_onchain_setup_check_blocks_live, t21_reconcile_counts_the_bid_once,
         t22_builder_rejection_is_not_a_failure, t23_oversized_trade_is_capped_not_rejected]


def main():
    passed = 0
    for t in TESTS:
        try:
            detail = t()
            passed += 1
            print(f"PASS  {t.__name__:<40} {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<40} {e}")
            traceback.print_exc(limit=3)
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
