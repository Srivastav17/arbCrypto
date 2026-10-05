"""ArbExecutorV2 test suite - LOCAL fork only (port 8547), fake funds, nothing reaches mainnet.

Checks the zero-capital flash execution against the engine's own predictions, and every security rule:
roles (owner / executor / stranger), pool allow-list, pause, deadline block, profit guard, callbacks, and that
balances the contract already holds are never sold or taken.

Run:  python -m paper.tests.test_v2          (needs anvil - run on the server)
"""
import json
import sys
import time
import traceback

from eth_abi import encode
from eth_account import Account

import paper.tests.test_paper as tp
import s4_dex as s4
from common import Rpc, selector
from config import BSC_RPC_CALLS
from live.executor import NO_BID, execute_v2_data, parse_executed_v2
from paper import arb

V2 = json.loads((arb.pathlib.Path(arb.__file__).parent / "contracts" / "ArbExecutorV2.json").read_text(encoding="utf-8"))
PROXY = json.loads((arb.pathlib.Path(arb.__file__).parent / "contracts" / "TestProxyBid.json").read_text(encoding="utf-8"))
GAS = tp.GAS_PRICE


class Env2(tp.Env):
    def __init__(self):
        try:
            super().__init__()
            self._deploy()
        except Exception:
            if getattr(self, "fork", None):
                self.fork.close()          # never leave an anvil holding the test port
            raise

    def _deploy(self):
        self.owner, self.executor, self.stranger = Account.create(), Account.create(), Account.create()
        for a in (self.owner, self.executor, self.stranger):
            self.fork.set_native(a.address, 10 ** 18)
        rc = self.fork.send(self.owner, None, V2["bytecode"] + encode(["address", "address"],
                            [self.owner.address, self.executor.address]).hex(), 4_000_000, GAS)
        assert int(rc["status"], 16) == 1, "V2 deploy failed"
        self.v2 = rc["contractAddress"]

    def call(self, who, fn_sig, types, args):
        data = selector(fn_sig) + encode(types, args).hex()
        rc = self.fork.send(who, self.v2, data, 2_000_000, GAS)
        ok = int(rc["status"], 16) == 1
        return ok, ("" if ok else arb.revert_reason(self.fork, who.address, self.v2, data))

    def allow(self, *idxs):
        return self.call(self.owner, "setPools(address[],bool)", ["address[]", "bool"],
                         [[self.p.pools[i]["pair"] for i in idxs], True])

    def proxy(self):
        rc = self.fork.send(self.owner, None, PROXY["bytecode"], 1_000_000, GAS)
        return rc["contractAddress"]

    def native(self, addr):
        return int(self.fork.rpc("eth_getBalance", [addr, "latest"]), 16)

    def run(self, ia, ib, x, amount, min_profit=0, who=None, max_block=None, bid=None):
        who = who or self.executor
        raw = int(amount * 10 ** tp.POOLS.dec[x])
        head = int(self.fork.rpc("eth_blockNumber", []), 16)
        data = execute_v2_data(tp.TOK[x], raw, arb.leg(self.p.pools[ia]), arb.leg(self.p.pools[ib]),
                               int(min_profit * 10 ** tp.POOLS.dec[x]), head + 5 if max_block is None else max_block,
                               bid or NO_BID)
        before = arb.balance_of(self.fork, tp.TOK[x], self.v2)
        gas = self.fork.estimate_gas(who.address, self.v2, data) or 1_500_000
        rc = self.fork.send(who, self.v2, data, gas, GAS)
        ok = int(rc["status"], 16) == 1
        after = arb.balance_of(self.fork, tp.TOK[x], self.v2)
        return {"ok": ok, "rc": rc, "delta": (after - before) / 10 ** tp.POOLS.dec[x],
                "reason": "" if ok else arb.revert_reason(self.fork, who.address, self.v2, data),
                "event": parse_executed_v2(rc, self.v2) if ok else None}


def setup_gap(env, a, b, push=300, pair=("WBNB", "USDT")):
    ia, ib = tp.find(a, *pair), tp.find(b, *pair)
    inp, prof, mid = tp.profitable_case(env, ia, ib, "USDT", "WBNB", push)
    env.allow(ia, ib)
    return ia, ib, inp, prof


def check_flash(env, a, b, push):
    ia, ib, inp, prof = setup_gap(env, a, b, push)
    assert arb.balance_of(env.fork, tp.TOK["USDT"], env.v2) == 0, "contract must start empty"
    r = env.run(ia, ib, "USDT", inp)
    assert r["ok"], r["reason"]
    assert abs(r["delta"] - prof) / prof < 1e-4, f"actual {r['delta']} vs predicted {prof}"
    return (f"zero capital, input {inp:,.2f} USDT: predicted +{prof:.6f}, actual +{r['delta']:.6f}, "
            f"gas {int(r['rc']['gasUsed'], 16):,}")


# ------------------------------------------------------------------------------------------ execution
def t01_flash_v3_to_v3(env):
    return check_flash(env, "pancake_v3_0.05%", "uniswap_v3_0.05%", 300)


def t02_flash_pancake_v2_to_v3(env):
    return check_flash(env, "pancake_v2", "pancake_v3_0.01%", 1000)


def t03_flash_v3_to_v2(env):
    ia, ib = tp.find("pancake_v3_0.05%", "WBNB", "USDT"), tp.find("biswap", "WBNB", "USDT")
    inp, prof, _ = tp.profitable_case(env, ia, ib, "USDT", "WBNB", 300)
    env.allow(ia, ib)
    r = env.run(ia, ib, "USDT", inp)
    assert r["ok"], r["reason"]
    assert abs(r["delta"] - prof) / prof < 1e-4, f"actual {r['delta']} vs predicted {prof}"
    return f"v3 flash -> biswap v2: predicted +{prof:.6f}, actual +{r['delta']:.6f} USDT"


def t04_event_matches_balance(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    r = env.run(ia, ib, "USDT", inp)
    assert r["ok"], r["reason"]
    ev = r["event"]
    assert abs(ev[3] / 1e18 - r["delta"]) < 1e-12 and ev[2] > 0, ev
    assert ev[1].lower() == tp.TOK["WBNB"], ev
    return f"event profit {ev[3] / 1e18:.8f} == balance change; mid sold {ev[2] / 1e18:.6f} WBNB"


# ------------------------------------------------------------------------------------------ guards
def t05_profit_guard_and_no_gap(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    r = env.run(ia, ib, "USDT", inp, min_profit=prof * 2)
    assert not r["ok"] and "profit below minimum" in r["reason"] and r["delta"] == 0, r["reason"]
    r2 = env.run(ib, ia, "USDT", 100)                                      # wrong direction = a loss
    assert not r2["ok"] and r2["delta"] == 0, r2["reason"]
    return f"minProfit 2x real -> '{r['reason']}'; losing direction -> '{r2['reason']}'"


def t06_roles(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    for who, name in ((env.owner, "owner"), (env.stranger, "stranger")):
        r = env.run(ia, ib, "USDT", inp, who=who)
        assert not r["ok"] and "not executor" in r["reason"], (name, r["reason"])
    r = env.run(ia, ib, "USDT", inp)
    assert r["ok"], r["reason"]
    raw = int(r["delta"] * 1e18)
    for who in (env.executor, env.stranger):
        ok, why = env.call(who, "withdraw(address,uint256)", ["address", "uint256"], [tp.TOK["USDT"], raw])
        assert not ok and "not owner" in why, why
        ok, why = env.call(who, "setPools(address[],bool)", ["address[]", "bool"], [[env.stranger.address], True])
        assert not ok and "not owner" in why, why
        ok, why = env.call(who, "setExecutor(address)", ["address"], [env.stranger.address])
        assert not ok and "not owner" in why, why
    ok, why = env.call(env.owner, "withdraw(address,uint256)", ["address", "uint256"], [tp.TOK["USDT"], raw])
    assert ok, why
    got = arb.balance_of(env.fork, tp.TOK["USDT"], env.owner.address)
    assert got == raw, (got, raw)
    return "owner/stranger cannot execute; executor/stranger cannot withdraw, add pools or swap executor; " \
           f"owner withdrew {raw / 1e18:.6f} USDT to itself"


def t07_pool_allow_list(env):
    ia, ib = tp.find("pancake_v3_0.05%", "WBNB", "USDT"), tp.find("uniswap_v3_0.05%", "WBNB", "USDT")
    tp.profitable_case(env, ia, ib, "USDT", "WBNB", 300)
    env.call(env.owner, "setPools(address[],bool)", ["address[]", "bool"], [[env.p.pools[ia]["pair"]], True])
    r = env.run(ia, ib, "USDT", 100)
    assert not r["ok"] and "pool not allowed" in r["reason"], r["reason"]
    return f"leg B not allow-listed -> '{r['reason']}'"


def t08_pause(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    ok, why = env.call(env.executor, "pause()", [], [])
    assert ok, why
    r = env.run(ia, ib, "USDT", inp)
    assert not r["ok"] and "paused" in r["reason"], r["reason"]
    ok, why = env.call(env.executor, "unpause()", [], [])
    assert not ok and "not owner" in why, why
    ok, why = env.call(env.owner, "unpause()", [], [])
    assert ok, why
    assert env.run(ia, ib, "USDT", inp)["ok"]
    return "executor paused -> trades refused; executor cannot unpause; owner unpaused -> trade ok"


def t09_deadline(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    head = int(env.fork.rpc("eth_blockNumber", []), 16)
    r = env.run(ia, ib, "USDT", inp, max_block=head)              # the tx lands in head + 1
    assert not r["ok"] and "too late" in r["reason"], r["reason"]
    return f"maxBlock {head} reached -> '{r['reason']}'"


def t10_callbacks_locked(env):
    for sig, types, args in (
            ("pancakeV3SwapCallback(int256,int256,bytes)", ["int256", "int256", "bytes"], [10 ** 18, 0, b"\x00" * 64]),
            ("uniswapV3SwapCallback(int256,int256,bytes)", ["int256", "int256", "bytes"], [10 ** 18, 0, b"\x00" * 64]),
            ("pancakeCall(address,uint256,uint256,bytes)", ["address", "uint256", "uint256", "bytes"],
             [env.v2, 0, 0, b"\x00" * 64])):
        ok, why = env.call(env.stranger, sig, types, args)
        assert not ok and "unexpected callback" in why, (sig, why)
    return "direct calls to all three callbacks outside a trade -> 'unexpected callback'"


def t11_existing_balances_untouched(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    arb.fund_token(env.fork, tp.TOK["WBNB"], env.v2, 5 * 10 ** 18)       # earlier profits held in the MID token
    r = env.run(ia, ib, "USDT", inp)
    assert r["ok"], r["reason"]
    left = arb.balance_of(env.fork, tp.TOK["WBNB"], env.v2)
    assert left == 5 * 10 ** 18, f"held WBNB changed: {left}"
    return "5 WBNB already in the contract: trade profit booked, held WBNB unchanged"


def t12_bid_paid_after_profit(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    px = env.proxy()
    env.fork.set_native(env.v2, 10 ** 18)                                   # BNB float for bids (fork only)
    ok, why = env.call(env.owner, "setBidSettings(address,bool,uint256)", ["address", "bool", "uint256"],
                       [px, True, 10 ** 16])
    assert ok, why
    refund = "0x" + "66" * 20
    r = env.run(ia, ib, "USDT", inp, bid=(px, refund, 10380050, 5 * 10 ** 15))
    assert r["ok"], r["reason"]
    total = int(env.fork.rpc("eth_call", [{"to": px, "data": selector("total()")}, "latest"]), 16)
    cfg = int(env.fork.rpc("eth_call", [{"to": px, "data": selector("lastCfg()")}, "latest"]), 16)
    assert total == 5 * 10 ** 15 and cfg == 10380050, (total, cfg)
    assert env.native(env.v2) == 10 ** 18 - 5 * 10 ** 15
    return f"profitable trade (+{r['delta']:.2f} USDT) paid a 0.005 BNB bid to the auction with refundCfg {cfg}"


def t13_bid_guards(env):
    ia, ib, inp, prof = setup_gap(env, "pancake_v3_0.05%", "uniswap_v3_0.05%")
    px, other = env.proxy(), env.proxy()
    env.fork.set_native(env.v2, 10 ** 18)
    env.call(env.owner, "setBidSettings(address,bool,uint256)", ["address", "bool", "uint256"], [px, True, 10 ** 16])
    r = env.run(ia, ib, "USDT", inp, bid=(other, env.stranger.address, 0, 10 ** 15))
    assert not r["ok"] and "bid target not allowed" in r["reason"], r["reason"]
    r = env.run(ia, ib, "USDT", inp, bid=(px, env.stranger.address, 0, 2 * 10 ** 16))
    assert not r["ok"] and "bid above cap" in r["reason"], r["reason"]
    r = env.run(ib, ia, "USDT", 100, bid=(px, env.stranger.address, 0, 10 ** 15))       # losing trade
    assert not r["ok"] and "profit below minimum" in r["reason"], r["reason"]
    assert env.native(env.v2) == 10 ** 18, "BNB left the contract on a refused trade"
    ok, why = env.call(env.executor, "setBidSettings(address,bool,uint256)", ["address", "bool", "uint256"],
                       [other, True, 10 ** 30])
    assert not ok and "not owner" in why, why
    return "unapproved bid target, bid above cap and losing trade all refused with BNB untouched; "            "executor cannot change bid settings"


def t14_deploy_script_calldata(env):
    from live import deploy
    rc = env.fork.send(env.executor, None, deploy.deploy_data(env.owner.address, env.executor.address), 4_000_000, GAS)
    assert int(rc["status"], 16) == 1, "deploy_data did not deploy"
    c = rc["contractAddress"]
    owner = "0x" + env.fork.rpc("eth_call", [{"to": c, "data": selector("owner()")}, "latest"])[-40:]
    assert owner.lower() == env.owner.address.lower(), "deployer (hot key) must NOT become owner"
    pools = [p["pair"] for p in env.p.pools[:60]]
    px = env.proxy()
    for desc, to, data in deploy.owner_calls(c, pools, px, 10 ** 16):
        rc = env.fork.send(env.owner, to, data, 3_000_000, GAS)
        assert int(rc["status"], 16) == 1, f"owner call failed: {desc}"
    ok = [int(env.fork.rpc("eth_call", [{"to": c, "data": selector("allowedPool(address)") +
                                         encode(["address"], [p]).hex()}, "latest"]), 16) for p in pools]
    cap = int(env.fork.rpc("eth_call", [{"to": c, "data": selector("maxBidWei()")}, "latest"]), 16)
    assert all(ok) and cap == 10 ** 16, (sum(ok), cap)
    return f"deployed by the hot key with the cold wallet as owner; owner calls allow-listed {len(pools)} pools "            f"(2 batches) + bid target, cap 0.01 BNB"


TESTS = [t01_flash_v3_to_v3, t02_flash_pancake_v2_to_v3, t03_flash_v3_to_v2, t04_event_matches_balance,
         t05_profit_guard_and_no_gap, t06_roles, t07_pool_allow_list, t08_pause, t09_deadline,
         t10_callbacks_locked, t11_existing_balances_untouched, t12_bid_paid_after_profit, t13_bid_guards,
         t14_deploy_script_calldata]


def main():
    print("discovering pools (mainnet reads only)...")
    tp.POOLS = s4.Pools(Rpc(BSC_RPC_CALLS))
    passed = 0
    for t in TESTS:
        env, t0 = None, time.time()
        try:
            env = Env2()
            detail = t(env)
            passed += 1
            print(f"PASS  {t.__name__:<36} {time.time() - t0:5.1f}s  {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<36} {time.time() - t0:5.1f}s  {e}")
            traceback.print_exc(limit=3)
        finally:
            if env:
                env.close()
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
