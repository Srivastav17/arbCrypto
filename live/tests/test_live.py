"""Live-layer tests - deterministic, no network, nothing is ever sent.  Run:  python -m live.tests.test_live"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import traceback

os.environ.setdefault("ARB_LOG", "live_tests")   # keep test output out of the production live_exec.log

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


def executor(mode, enabled, with_key=True, builder_url=None):
    saved = dict(TRADING)
    TRADING.update(mode=mode, enabled=enabled, contract="0x" + "44" * 20, kill_file=os.path.join(TMP, "KILL"),
                   builders=[f"blockrazor={builder_url}"] if builder_url else [], builder_token="tok")
    ex = lx.LiveExecutor()
    ex.pools, ex.rpc = StubPools(), StubRpc()
    ex.wallet = WALLET if with_key else None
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
        need = 0.02 + 4.0 * TRADING["builder_bid_share"] + TRADING["min_net_profit_usd"]
        assert abs(r["min_profit_tokens"] - need) < 1e-6, (r["min_profit_tokens"], need)
        return f"on-chain minProfit {r['min_profit_tokens']:.2f} USDT = gas + bid + min net"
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


TESTS = [t01_defaults_never_send, t02_everything_allowed_sends, t03_each_limit_blocks,
         t04_switches_block_but_trade_is_judged, t05_kill_switch, t06_bid_is_counted,
         t07_paper_builds_everything_never_sends, t08_live_without_builder_never_sends, t09_non_flash_leg_a_blocked,
         t10_min_profit_covers_gas_and_bid, t11_blockrazor_request_format, t12_live_end_to_end_with_fake_builder,
         t13_paper_vs_live_equivalence, t14_broadcast_guard, t15_only_approved_files_can_send,
         t16_streams_and_builder_from_config, t17_outcome_of_pending_opportunity,
         t18_landing_check_starts_when_trigger_is_mined]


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
