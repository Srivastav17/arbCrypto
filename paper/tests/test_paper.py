"""Paper-execution test suite. Every test runs on its OWN fresh local fork of the latest BSC block
(port 8547, so it never collides with the live paper executor on 8546). No mainnet transaction is ever sent.

Gaps are created for real on the fork: a large swap pushes one pool's price (TestSwapper), then the engine's
own maths (s4_dex.best_arb, multi-tick v3) predicts the arbitrage and ArbExecutor executes it in one transaction.

Run:  python -m paper.tests.test_paper          (from the project folder)
"""
import os
import sys
import time
import traceback

os.environ.setdefault("ARB_LOG", "paper_tests")

from eth_abi import encode  # noqa: E402
from eth_account import Account  # noqa: E402

import s4_dex as s4  # noqa: E402
from common import Rpc, selector  # noqa: E402
from config import BSC_RPC_CALLS, DEX  # noqa: E402
from paper import arb  # noqa: E402
from paper.fork import Fork, SafetyError, check_paper_mode, load_wallet  # noqa: E402

PORT = 8547
TOK = {k: v.lower() for k, v in DEX["tokens"].items()}
SWAPPER = __import__("json").loads((arb.pathlib.Path(arb.__file__).parent / "contracts" / "TestSwapper.json")
                                   .read_text(encoding="utf-8"))
GAS_PRICE = 50_000_000          # 0.05 gwei, BSC's usual price
POOLS = None


def find(dex, a, b):
    key = tuple(sorted((a, b)))
    for i, p in enumerate(POOLS.pools):
        if p["dex"] == dex and tuple(sorted((p["t0"], p["t1"]))) == key:
            return i
    return None


class Env:
    """Fresh fork + deployed contracts + a pool reader that reads the FORK (not mainnet)."""

    def __init__(self):
        self.fork = Fork(block=None, port=PORT)
        self.wallet = load_wallet()
        self.fork.set_native(self.wallet.address, 100 * 10 ** 18)            # fake BNB
        self.arb = arb.deploy(self.fork, self.wallet, GAS_PRICE)
        rc = self.fork.send(self.wallet, None, SWAPPER["bytecode"], 3_000_000, GAS_PRICE)
        self.swapper = rc["contractAddress"]
        self.p = POOLS.clone()
        self.p.rpc = Rpc(self.fork.url)
        self.p.node_rpcs = [Rpc(self.fork.url)]
        self.p.batch_ok = None

    def states(self, idxs):
        url = self.fork.url
        blk = hex(int(self.fork.rpc("eth_blockNumber", []), 16))
        st = self.p.reserves(blk, url)
        v3 = [i for i in idxs if self.p.pools[i]["kind"] == "v3"]
        if v3:
            self.p.load_ticks(v3, st)
        return st

    def push(self, i, token_in, amount):
        """Move pool i's price with one big swap (fake funds)."""
        raw = int(amount * 10 ** POOLS.dec[token_in])
        arb.fund_token(self.fork, TOK[token_in], self.swapper, raw)
        data = selector(f"swapOnce({arb.LEG},address,uint256)") + encode(
            [arb.LEG, "address", "uint256"], [arb.leg(self.p.pools[i]), TOK[token_in], raw]).hex()
        rc = self.fork.send(self.wallet, self.swapper, data, 3_000_000, GAS_PRICE)
        assert int(rc["status"], 16) == 1, "price push failed"

    def predict(self, ia, ib, x, y):
        st = self.states([ia, ib])
        inp, prof = s4.best_arb(self.p, ia, st[ia], ib, st[ib], x, y)
        mid = self.p.swap(ia, st[ia], x, inp) if inp else 0
        return inp, prof, mid

    def execute(self, ia, ib, x, y, amount, min_mid, min_profit, fund=None):
        raw_in = int(amount * 10 ** POOLS.dec[x])
        arb.fund_token(self.fork, TOK[x], self.arb, raw_in if fund is None else fund)
        before = arb.balance_of(self.fork, TOK[x], self.arb)
        data = arb.execute_data(TOK[x], raw_in, arb.leg(self.p.pools[ia]), arb.leg(self.p.pools[ib]),
                                int(min_mid * 10 ** POOLS.dec[y]), int(min_profit * 10 ** POOLS.dec[x]))
        gas = self.fork.estimate_gas(self.wallet.address, self.arb, data) or 1_500_000
        rc = self.fork.send(self.wallet, self.arb, data, gas, GAS_PRICE)
        after = arb.balance_of(self.fork, TOK[x], self.arb)
        ok = int(rc["status"], 16) == 1
        reason = "" if ok else ("out of gas" if int(rc["gasUsed"], 16) >= gas
                                else arb.revert_reason(self.fork, self.wallet.address, self.arb, data))
        return {"ok": ok, "reason": reason, "rc": rc, "delta": (after - before) / 10 ** POOLS.dec[x],
                "event": arb.parse_executed(rc, self.arb) if ok else None, "data": data}

    def close(self):
        self.fork.close()


def profitable_case(env, ia, ib, x, y, push_amount):
    """Push pool A's price down (sell y into it), so buying y on A and selling on B is profitable."""
    env.push(ia, y, push_amount)
    inp, prof, mid = env.predict(ia, ib, x, y)
    assert inp > 0 and prof > 0, f"no gap after push (profit {prof})"
    return inp, prof, mid


# ------------------------------------------------------------------------------------------ tests
def t01_v2_to_v2(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("biswap", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 1000)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 0.995, 0)
    assert r["ok"], r["reason"]
    assert abs(r["delta"] - prof) / prof < 1e-4, f"actual {r['delta']} vs predicted {prof}"
    return f"input {inp:,.2f} USDT: predicted +{prof:.6f}, actual +{r['delta']:.6f} USDT, gas {int(r['rc']['gasUsed'], 16):,}"


def t02_v3_to_v3(env):
    ia, ib = find("pancake_v3_0.05%", "WBNB", "USDT"), find("uniswap_v3_0.05%", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 300)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 0.995, 0)
    assert r["ok"], r["reason"]
    assert abs(r["delta"] - prof) / prof < 1e-4, f"actual {r['delta']} vs predicted {prof}"
    return f"input {inp:,.2f} USDT: predicted +{prof:.6f}, actual +{r['delta']:.6f} USDT, gas {int(r['rc']['gasUsed'], 16):,}"


def t03_v2_to_v3(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("pancake_v3_0.01%", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 1000)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 0.995, 0)
    assert r["ok"], r["reason"]
    assert abs(r["delta"] - prof) / prof < 1e-4, f"actual {r['delta']} vs predicted {prof}"
    return f"input {inp:,.2f} USDT: predicted +{prof:.6f}, actual +{r['delta']:.6f} USDT, gas {int(r['rc']['gasUsed'], 16):,}"


def t04_unprofitable_reverts(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("biswap", "WBNB", "USDT")
    r = env.execute(ia, ib, "USDT", "WBNB", 100, 0, 0)        # no gap: fees make it a loss
    assert not r["ok"] and "profit below minimum" in r["reason"], r["reason"]
    assert r["delta"] == 0, "balance changed on a reverted trade"
    return f"reverted: '{r['reason']}', balance unchanged"


def t05_min_profit_guard(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("biswap", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 1000)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 0.995, prof * 2)   # demand twice the real profit
    assert not r["ok"] and "profit below minimum" in r["reason"], r["reason"]
    return f"profitable trade (+{prof:.4f}) refused with minProfit {prof * 2:.4f}: '{r['reason']}'"


def t06_slippage_guard(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("biswap", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 1000)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 1.01, 0)            # ask for 1% more than possible
    assert not r["ok"] and "slippage" in r["reason"], r["reason"]
    return f"refused when leg A delivers less than minMidOut: '{r['reason']}'"


def t07_insufficient_liquidity_and_balance(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("biswap", "WBNB", "USDT")
    r = env.execute(ia, ib, "USDT", "WBNB", 1000, 0, 0, fund=10 ** 18)     # contract holds only 1 USDT
    assert not r["ok"] and "insufficient balance" in r["reason"], r["reason"]
    thin = find("apeswap", "WBNB", "USDT")
    msg = f"underfunded contract refused ('{r['reason']}')"
    if thin is not None:                                                    # ~$4k pool, $50k trade
        r2 = env.execute(thin, ib, "USDT", "WBNB", 50_000, 0, 0)
        assert not r2["ok"], "trade through an almost empty pool should never be profitable"
        msg += f"; $50k through ApeSwap's thin pool refused ('{r2['reason']}')"
    return msg


def t08_wrong_pool(env):
    ia, ib = find("pancake_v2", "BTCB", "WBNB"), find("biswap", "WBNB", "USDT")   # BTCB/WBNB has no USDT
    r = env.execute(ia, ib, "USDT", "WBNB", 100, 0, 0)
    assert not r["ok"] and "token not in pool" in r["reason"], r["reason"]
    stranger = Account.create()                                            # in-memory, fork only
    env.fork.set_native(stranger.address, 10 ** 18)
    rc = env.fork.send(stranger, env.arb, r["data"], 1_500_000, GAS_PRICE)
    assert int(rc["status"], 16) == 0, "non-owner call must revert"
    return f"wrong pool refused ('{r['reason']}'); non-owner call refused"


def t09_gas(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("pancake_v3_0.01%", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 1000)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 0.995, 0)
    assert r["ok"], r["reason"]
    gas = int(r["rc"]["gasUsed"], 16)
    st = env.states([find("pancake_v2", "WBNB", "USDT")])
    bnb = st[find("pancake_v2", "WBNB", "USDT")]["r"]["USDT"] / st[find("pancake_v2", "WBNB", "USDT")]["r"]["WBNB"]
    usd = gas * GAS_PRICE / 1e18 * bnb
    assert 50_000 < gas < 15_000_000
    return f"gas used {gas:,} -> ${usd:.4f} at 0.05 gwei (engine assumes {DEX['gas_units']:,} units)"


def t10_balance_equals_profit(env):
    ia, ib = find("pancake_v2", "WBNB", "USDT"), find("biswap", "WBNB", "USDT")
    inp, prof, mid = profitable_case(env, ia, ib, "USDT", "WBNB", 1000)
    r = env.execute(ia, ib, "USDT", "WBNB", inp, mid * 0.995, 0)
    assert r["ok"], r["reason"]
    ev_profit = r["event"][3] / 10 ** POOLS.dec["USDT"]
    assert abs(ev_profit - r["delta"]) < 1e-12, f"event {ev_profit} != balance change {r['delta']}"
    return f"Executed event profit {ev_profit:.8f} == balance change {r['delta']:.8f} USDT"


def t11_safety_guards(_env):
    from paper import fork as forkmod
    saved = dict(forkmod.CFG)
    try:
        forkmod.CFG["live_execution"] = True
        try:
            check_paper_mode()
            raise AssertionError("LIVE_EXECUTION=true was not refused")
        except SafetyError:
            pass
    finally:
        forkmod.CFG.update(saved)
    f = object.__new__(Fork)
    f.url, f.client = "https://bsc-dataseed.bnbchain.org", "Geth/v1"
    try:
        f.send_raw("0x00")
        raise AssertionError("a non-local endpoint was not refused")
    except SafetyError:
        pass
    return "LIVE_EXECUTION=true refused; sending to a mainnet URL refused"


TESTS = [t01_v2_to_v2, t02_v3_to_v3, t03_v2_to_v3, t04_unprofitable_reverts, t05_min_profit_guard,
         t06_slippage_guard, t07_insufficient_liquidity_and_balance, t08_wrong_pool, t09_gas,
         t10_balance_equals_profit, t11_safety_guards]


def main():
    global POOLS
    print("discovering pools (mainnet reads only)...")
    POOLS = s4.Pools(Rpc(BSC_RPC_CALLS))
    passed = 0
    for t in TESTS:
        env = None
        t0 = time.time()
        try:
            env = Env() if t is not t11_safety_guards else None
            detail = t(env)
            passed += 1
            print(f"PASS  {t.__name__:<40} {time.time() - t0:5.1f}s  {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<40} {time.time() - t0:5.1f}s  {e}")
            traceback.print_exc(limit=2)
        finally:
            if env:
                env.close()
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
