"""Deploy and set up ArbExecutorV2 on BSC mainnet.

    python -m live.deploy plan   --owner 0xCOLD                    # read-only: what will be deployed + owner calls
    python -m live.deploy deploy --owner 0xCOLD --broadcast        # REAL mainnet transaction (asks you to type DEPLOY)
    python -m live.deploy owner-calls --contract 0xARB --bid-target 0xPROXYBID --max-bid-bnb 0.01
    python -m live.deploy check  --contract 0xARB                  # read-only readiness report

The contract is deployed FROM THE HOT EXECUTOR KEY (it only pays gas; the constructor makes the cold wallet the
owner). Everything that needs the owner - allow-listing pools and the bid target, the bid cap - is printed as
calldata for the COLD wallet to send itself (hardware wallet / BscScan "Write Contract"). This script never holds
the owner key.
"""
import argparse
import json
import pathlib
import sys

from eth_abi import encode
from eth_utils import is_address, to_checksum_address

from common import Rpc, selector
from config import BSC_RPC_CALLS, TRADING as CFG

ART = json.loads((pathlib.Path(__file__).parent.parent / "paper" / "contracts" / "ArbExecutorV2.json")
                 .read_text(encoding="utf-8"))
DOC_PROXY_BID = "0x74Ce839c6aDff544139f27C1257D34944B794605"   # BlockRazor docs example - confirm from the stream


def rpc():
    return Rpc(BSC_RPC_CALLS)


def executor():
    from live.wallet import load_executor
    if not (CFG["keystore"] and CFG["keystore_password_file"]):
        sys.exit("set EXECUTOR_KEYSTORE and EXECUTOR_PASSWORD_FILE (create with: python -m live.wallet new ...)")
    return load_executor(CFG["keystore"], CFG["keystore_password_file"])


def pool_addresses():
    import s4_dex
    return [to_checksum_address(p["pair"]) for p in s4_dex.Pools(rpc()).pools]


def deploy_data(owner, executor_addr):
    return ART["bytecode"] + encode(["address", "address"], [owner, executor_addr]).hex()


def owner_calls(contract, pools, bid_target, max_bid_wei):
    """(description, to, calldata) for the cold wallet to send."""
    calls = []
    for i in range(0, len(pools), 50):                      # keep each transaction small
        part = pools[i:i + 50]
        calls.append((f"setPools({len(part)} pools, true)", contract,
                      selector("setPools(address[],bool)") + encode(["address[]", "bool"], [part, True]).hex()))
    calls.append((f"setBidSettings({bid_target}, true, {max_bid_wei} wei)", contract,
                  selector("setBidSettings(address,bool,uint256)")
                  + encode(["address", "bool", "uint256"], [bid_target, True, max_bid_wei]).hex()))
    return calls


def cmd_plan(a):
    ex = executor()
    r = rpc()
    data = deploy_data(a.owner, ex.address)
    gas = int(r.call("eth_estimateGas", [{"from": ex.address, "data": data}]), 16)
    bal = int(r.call("eth_getBalance", [ex.address, "latest"]), 16)
    print(f"owner (cold, can withdraw):  {a.owner}")
    print(f"executor (hot, trades only): {ex.address}   balance {bal / 1e18:.5f} BNB")
    from live.simulate import create_address
    nonce = int(r.call("eth_getTransactionCount", [ex.address, "latest"]), 16)
    print(f"contract will be deployed at {create_address(ex.address, nonce)} (executor nonce {nonce}) - set "
          f"ARB_CONTRACT to this for PAPER trading; it changes if the executor sends any other transaction first")
    print(f"bytecode {len(ART['bytecode']) // 2 - 1:,} bytes; deploy gas ~{gas:,} "
          f"= {gas * CFG['gas_price_gwei'] / 1e9:.5f} BNB at {CFG['gas_price_gwei']} gwei")
    pools = pool_addresses()
    print(f"after deploy the OWNER must allow-list {len(pools)} pools and the bid target "
          f"(run 'owner-calls' with the deployed address)")


def cmd_deploy(a):
    ex = executor()
    r = rpc()
    data = deploy_data(a.owner, ex.address)
    gas = int(int(r.call("eth_estimateGas", [{"from": ex.address, "data": data}]), 16) * 1.2)
    nonce = int(r.call("eth_getTransactionCount", [ex.address, "pending"]), 16)
    tx = {"nonce": nonce, "gasPrice": int(CFG["gas_price_gwei"] * 1e9), "gas": gas, "value": 0, "data": data,
          "chainId": CFG["chain_id"]}
    print(f"MAINNET deploy from {ex.address}: owner {a.owner}, gas {gas:,}, nonce {nonce}")
    if not a.broadcast:
        sys.exit("dry run - add --broadcast to send")
    if input("type DEPLOY to send this transaction to BSC mainnet: ").strip() != "DEPLOY":
        sys.exit("cancelled")
    signed = ex.sign_transaction(tx)
    from live import broadcast
    with broadcast.permit("contract deployment", operator_confirmed=True):   # a human typed DEPLOY above
        h = r.call("eth_sendRawTransaction", ["0x" + signed.raw_transaction.hex().removeprefix("0x")])
    print("sent:", h, "- waiting for the receipt...")
    import time
    for _ in range(120):
        rc = r.call("eth_getTransactionReceipt", [h])
        if rc:
            ok = int(rc["status"], 16) == 1
            print("DEPLOYED at", rc["contractAddress"] if ok else "- FAILED (reverted)")
            if ok:
                print(f"next: set ARB_CONTRACT={rc['contractAddress']} and run 'owner-calls'")
            return
        time.sleep(1)
    print("no receipt yet - check the hash on bscscan")


def cmd_owner_calls(a):
    pools = pool_addresses()
    calls = owner_calls(to_checksum_address(a.contract), pools, to_checksum_address(a.bid_target),
                        int(a.max_bid_bnb * 1e18))
    print(f"Send these {len(calls)} transactions FROM THE OWNER (cold) wallet to {a.contract}, value 0:\n")
    for i, (desc, to, data) in enumerate(calls, 1):
        print(f"{i}. {desc}\n   to:   {to}\n   data: {data}\n")
    if a.bid_target.lower() == DOC_PROXY_BID.lower():
        print("NOTE: the bid target is the address from BlockRazor's docs example - confirm it matches the "
              "'proxyBidContract' field in the live stream before sending.")


def cmd_check(a):
    r, c = rpc(), to_checksum_address(a.contract)

    def read(sig, types=(), args=()):
        return r.call("eth_call", [{"to": c, "data": selector(sig) + (encode(list(types), list(args)).hex()
                                                                      if types else "")}, "latest"])
    owner = "0x" + read("owner()")[-40:]
    ex_addr = "0x" + read("executor()")[-40:]
    paused = int(read("paused()"), 16) == 1
    max_bid = int(read("maxBidWei()"), 16)
    pools = pool_addresses()
    allowed = sum(int(read("allowedPool(address)", ["address"], [p]), 16) == 1 for p in pools)
    bnb = int(r.call("eth_getBalance", [c, "latest"]), 16)
    problems = []
    if CFG["keystore"]:
        mine = executor().address
        if mine.lower() != ex_addr.lower():
            problems.append(f"contract executor {ex_addr} is not this server's key {mine}")
    if paused:
        problems.append("contract is PAUSED")
    if allowed == 0:
        problems.append("no pools allow-listed")
    if max_bid == 0:
        problems.append("bid cap is 0 - no backrun bid can be paid")
    if bnb == 0:
        problems.append("contract holds no BNB for bids")
    print(f"contract {c}\n  owner    {owner}\n  executor {ex_addr}\n  paused   {paused}\n"
          f"  pools    {allowed}/{len(pools)} allow-listed\n  bid cap  {max_bid / 1e18:.5f} BNB\n"
          f"  BNB      {bnb / 1e18:.5f} (bid float)")
    print("READY" if not problems else "NOT READY:\n  - " + "\n  - ".join(problems))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "deploy"):
        s = sub.add_parser(name)
        s.add_argument("--owner", required=True)
        if name == "deploy":
            s.add_argument("--broadcast", action="store_true")
    s = sub.add_parser("owner-calls")
    s.add_argument("--contract", required=True)
    s.add_argument("--bid-target", default=DOC_PROXY_BID)
    s.add_argument("--max-bid-bnb", type=float, default=CFG["max_bid_bnb"])
    s = sub.add_parser("check")
    s.add_argument("--contract", required=True)
    a = p.parse_args()
    for k in ("owner", "contract", "bid_target"):
        v = getattr(a, k, None)
        if v is not None and not is_address(v):
            sys.exit(f"--{k.replace('_', '-')} is not an address: {v}")
    if getattr(a, "owner", None):
        a.owner = to_checksum_address(a.owner)
    {"plan": cmd_plan, "deploy": cmd_deploy, "owner-calls": cmd_owner_calls, "check": cmd_check}[a.cmd](a)


if __name__ == "__main__":
    main()
