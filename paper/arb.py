"""ArbExecutor contract helpers on a LOCAL fork: deploy, fund (fake balances), execute, decode results."""
import json
import pathlib

from eth_abi import decode, encode
from eth_hash.auto import keccak

from common import selector, topic
from paper.fork import RpcFailed

ART = json.loads((pathlib.Path(__file__).parent / "contracts" / "ArbExecutor.json").read_text(encoding="utf-8"))
LEG = "(uint8,address,uint16)"
EXECUTE = selector(f"execute(address,uint256,{LEG},{LEG},uint256,uint256)")
EXECUTED = topic("Executed(address,uint256,address,uint256,uint256,uint256)")
BALANCE_OF = selector("balanceOf(address)")
V2, V3 = 0, 1


def leg(pool):
    """Contract Leg for a Strategy-4/6 pool dict."""
    if pool["kind"] == "v2":
        return (V2, pool["pair"], round(pool["fee"] * 10000))
    return (V3, pool["pair"], 0)


def execute_data(token_in, amount_in, leg_a, leg_b, min_mid_out, min_profit):
    return EXECUTE + encode(["address", "uint256", LEG, LEG, "uint256", "uint256"],
                            [token_in, int(amount_in), leg_a, leg_b, int(min_mid_out), int(min_profit)]).hex()


def deploy(fork, wallet, gas_price):
    rc = fork.send(wallet, None, ART["bytecode"], 3_000_000, gas_price)
    if int(rc["status"], 16) != 1:
        raise RuntimeError("ArbExecutor deployment failed on the fork")
    return rc["contractAddress"]


def balance_of(fork, token, holder):
    return int(fork.rpc("eth_call", [{"to": token, "data": BALANCE_OF + encode(["address"], [holder]).hex()},
                                     "latest"]), 16)


_slot_cache = {}


def fund_token(fork, token, holder, amount):
    """Give `holder` exactly `amount` of `token` INSIDE THE FORK by writing the token's balance storage.
    Finds the balances mapping slot by trial (standard Solidity / Vyper layouts)."""
    token = token.lower()
    value = "0x" + int(amount).to_bytes(32, "big").hex()
    slots = [_slot_cache[token]] if token in _slot_cache else [(s, v) for s in range(0, 40) for v in (False, True)]
    for slot, vyper in slots:
        a, b = encode(["address"], [holder]), encode(["uint256"], [slot])
        key = "0x" + keccak(b + a if vyper else a + b).hex()
        old = fork.rpc("eth_getStorageAt", [token, key, "latest"])
        fork.rpc("anvil_setStorageAt", [token, key, value])
        if balance_of(fork, token, holder) == int(amount):
            _slot_cache[token] = (slot, vyper)
            return
        fork.rpc("anvil_setStorageAt", [token, key, "0x" + int(old, 16).to_bytes(32, "big").hex()])
    raise RuntimeError(f"could not locate the balance slot of token {token}")


def revert_reason(fork, sender, to, data):
    """Re-run the call (state is unchanged after a revert) to read the revert message."""
    try:
        fork.rpc("eth_call", [{"from": sender, "to": to, "data": data, "gas": hex(5_000_000)}, "latest"])
        return "reverted (call succeeds now - state-dependent)"
    except RpcFailed as e:
        err = e.error if isinstance(e.error, dict) else {}
        raw = err.get("data")
        if isinstance(raw, dict):
            raw = raw.get("data")
        if isinstance(raw, str) and raw.startswith("0x08c379a0"):
            return decode(["string"], bytes.fromhex(raw[10:]))[0]
        return err.get("message", str(e))[:200]


def parse_executed(receipt, contract):
    """(midToken, midOut, amountOut, profit) from the Executed event, or None."""
    for lg in receipt.get("logs", []):
        if lg["address"].lower() == contract.lower() and lg["topics"][0] == EXECUTED:
            _amt_in, mid_token, mid_out, out, profit = decode(
                ["uint256", "address", "uint256", "uint256", "uint256"], bytes.fromhex(lg["data"][2:]))
            return mid_token, mid_out, out, profit
    return None


# ---- pool state as seen on the fork (same units as the engine: raw ints) ----
def v2_reserves(fork, pair):
    r = fork.rpc("eth_call", [{"to": pair, "data": selector("getReserves()")}, "latest"])
    return int(r[2:66], 16), int(r[66:130], 16)


def v3_slot0(fork, pool):
    r = fork.rpc("eth_call", [{"to": pool, "data": selector("slot0()")}, "latest"])
    liq = int(fork.rpc("eth_call", [{"to": pool, "data": selector("liquidity()")}, "latest"]), 16)
    tick = int(r[66:130], 16)
    if tick >= 1 << 255:
        tick -= 1 << 256
    return int(r[2:66], 16), tick, liq
