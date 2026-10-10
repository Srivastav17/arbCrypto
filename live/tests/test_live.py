"""Live-layer tests - deterministic, no network, nothing is ever sent.  Run:  python -m live.tests.test_live"""
import os
import sqlite3
import sys
import tempfile
import time
import traceback

os.environ.setdefault("ARB_LOG", "live_tests")   # keep test output out of the production live_exec.log

from eth_account import Account  # noqa: E402

from config import TRADING  # noqa: E402
from live import builders, risk  # noqa: E402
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
    for c, word in ((cfg(mode="SHADOW"), "TRADING_MODE=SHADOW"), (cfg(enabled=False), "TRADING_ENABLED=false")):
        d = ok(c=c)
        assert not d.send and d.would_trade and word in d.switch_reasons, d
    d = ok(missing=["builder adapter"])
    assert not d.send and "missing builder adapter" in d.switch_reasons
    return "SHADOW / disabled / missing setup: not sent, but would_trade still recorded"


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


# ------------------------------------------------------------------------------------------ executor (shadow)
class StubPools:
    dec = {"USDT": 18, "WBNB": 18}
    pools = [{"kind": "v3", "dex": "pancake_v3_0.01%", "pair": "0x" + "11" * 20, "fee": 0.0001},
             {"kind": "v3", "dex": "uniswap_v3_0.05%", "pair": "0x" + "22" * 20, "fee": 0.0005},
             {"kind": "v2", "dex": "biswap", "pair": "0x" + "33" * 20, "fee": 0.002}]


def executor(mode, enabled, with_key=True):
    saved = dict(TRADING)
    TRADING.update(mode=mode, enabled=enabled, contract="0x" + "44" * 20, kill_file=os.path.join(TMP, "KILL"),
                   builders=[])
    ex = lx.LiveExecutor()
    ex.pools = StubPools()
    ex.wallet = Account.create() if with_key else None
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(lx.SCHEMA)
    return ex, conn, saved


def t07_shadow_signs_but_never_sends():
    ex, conn, saved = executor("SHADOW", True)
    try:
        ex.send = lambda *a: (_ for _ in ()).throw(AssertionError("send() called in SHADOW"))
        ex.handle(conn, opp())
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["would_trade"] == 1 and r["sent"] == 0 and r["status"] == "would trade", dict(r)
        assert r["signed_tx_hash"] and "TRADING_MODE=SHADOW" in r["reasons"], dict(r)
        return f"signed {r['signed_tx_hash'][:12]}..., not sent; min profit {r['min_profit_tokens']:.2f} USDT"
    finally:
        TRADING.clear()
        TRADING.update(saved)


def t08_live_without_builder_never_sends():
    ex, conn, saved = executor("LIVE", True)
    try:
        ex.send = lambda *a: (_ for _ in ()).throw(AssertionError("send() called without a builder"))
        ex.handle(conn, opp())
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["sent"] == 0 and "missing builder adapter" in r["reasons"], dict(r)
        return f"LIVE + enabled but no builder adapter -> '{r['reasons']}'"
    finally:
        TRADING.clear()
        TRADING.update(saved)


def t09_non_flash_leg_a_blocked():
    ex, conn, saved = executor("SHADOW", True)
    try:
        o = opp()
        o["gap"]["exec"]["ia"] = 2                                     # biswap v2 as leg A
        ex.handle(conn, o)
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["would_trade"] == 0 and "cannot be flash-swapped" in r["reasons"], dict(r)
        return "biswap as leg A -> blocked (contract only flash-swaps PancakeSwap v2 / v3)"
    finally:
        TRADING.clear()
        TRADING.update(saved)


def t10_min_profit_covers_gas_and_bid():
    ex, conn, saved = executor("SHADOW", True)
    try:
        ex.handle(conn, opp(gross=4.0, gas=0.02))
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        need = 0.02 + 4.0 * TRADING["builder_bid_share"] + TRADING["min_net_profit_usd"]
        assert abs(r["min_profit_tokens"] - need) < 1e-6, (r["min_profit_tokens"], need)
        return f"on-chain minProfit {r['min_profit_tokens']:.2f} USDT = gas + bid + min net"
    finally:
        TRADING.clear()
        TRADING.update(saved)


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
    try:
        b = builders.BlockRazor(fb.url, token="tok")
        assert b.send_backrun("0x" + "ab" * 32, "0xf86b", 101) == "0x1111"
        req = fb.got[0]
        assert req["method"] == "eth_sendMevBundle" and req["_auth"] == "Bearer tok", req
        p = req["params"][0]
        assert p == {"hash": "0x" + "ab" * 32, "txs": ["0xf86b"], "revertingTxHashes": [], "maxBlockNumber": 101}, p
    finally:
        fb.close()
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "jsonerror": {"code": -38000, "message": "nonce too low"}})
    try:
        builders.BlockRazor(fb.url).send_backrun("0x" + "ab" * 32, "0xf86b", 101)
        raise AssertionError("an error reply was not raised")
    except builders.BuilderError as e:
        assert "nonce too low" in str(e)
    finally:
        fb.close()
    return "eth_sendMevBundle {hash, txs:[1 raw tx], revertingTxHashes:[], maxBlockNumber} + Bearer auth; "            "'jsonerror' replies raise"


def t12_live_end_to_end_with_fake_builder():
    fb = FakeBuilder({"jsonrpc": "2.0", "id": 1, "result": "0xbundle"})
    ex, conn, saved = executor("LIVE", True)
    try:
        ex.builders = [builders.BlockRazor(fb.url)]
        ex.rpc = type("R", (), {"call": staticmethod(lambda m, p, **k: "0x7")})()     # account nonce 7
        o = opp()
        o["trigger"]["endpoint"] = fb.url
        ex.handle(conn, o)
        r = conn.execute("SELECT * FROM live_trades").fetchone()
        assert r["sent"] == 1 and r["status"] == "sent" and r["bundle_ids"] == "blockrazor:0xbundle", dict(r)
        raw = fb.got[0]["params"][0]["txs"][0]
        tx = Account.recover_transaction(raw)
        assert tx.lower() == ex.wallet.address.lower()
        from eth_account._utils.legacy_transactions import Transaction
        t = Transaction.from_bytes(bytes.fromhex(raw[2:]))
        assert t.nonce == 7 and t.gasPrice == int(TRADING["gas_price_gwei"] * 1e9), (t.nonce, t.gasPrice)
        assert fb.got[0]["params"][0]["hash"] == o["trigger"]["hash"]
        risk.engage_kill(TRADING, "test")                                              # kill switch: nothing sent
        try:
            ex.handle(conn, opp())
        finally:
            os.remove(TRADING["kill_file"])
        assert len(fb.got) == 1, "sent while the kill switch was on"
        return f"LIVE: signed by the executor (nonce 7, {TRADING['gas_price_gwei']} gwei), sent as backrun of "                f"the target hash -> 'sent'; with the kill file present nothing was sent"
    finally:
        fb.close()
        TRADING.clear()
        TRADING.update(saved)


TESTS = [t01_defaults_never_send, t02_everything_allowed_sends, t03_each_limit_blocks,
         t04_switches_block_but_trade_is_judged, t05_kill_switch, t06_bid_is_counted,
         t07_shadow_signs_but_never_sends, t08_live_without_builder_never_sends, t09_non_flash_leg_a_blocked,
         t10_min_profit_covers_gas_and_bid, t11_blockrazor_request_format, t12_live_end_to_end_with_fake_builder]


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
