"""Does the local fork reproduce real BSC blocks? Replays every transaction of recent mainnet blocks on an Anvil fork
of the previous block and compares each receipt (status, gas used) with the real one.

    python diag_fork_replay.py [hardfork] [n_blocks]      # e.g. prague 4

Blocks containing an EIP-7702 (type 4) transaction are preferred, since those are what an older hardfork rejects.
Read-only: everything runs on a local fork.
"""
import sys
import time

from common import Rpc
from config import PAPER
from paper.fork import Fork, RpcFailed

PAPER["hardfork"] = sys.argv[1] if len(sys.argv) > 1 else PAPER["hardfork"]
N = int(sys.argv[2]) if len(sys.argv) > 2 else 4
PREFIX = int(sys.argv[3]) if len(sys.argv) > 3 else 0      # replay only the first PREFIX txs (= a landing check)
rpc = Rpc(",".join(PAPER["fork_rpcs"]))


def pick_blocks(n=None):
    head = int(rpc.call("eth_blockNumber", []), 16) - 5
    with7702, plain = [], []
    for b in range(head, head - 12, -1):                # few full-block reads: the free nodes also serve the bot
        blk = rpc.call("eth_getBlockByNumber", [hex(b), True])
        (with7702 if any(t.get("type") == "0x4" for t in blk["transactions"]) else plain).append(blk)
        if len(with7702) >= (n or N):
            break
    return (with7702 + plain)[:n or N]


def replay(blk):
    n = int(blk["number"], 16)
    user = [t for t in blk["transactions"] if not (int(t.get("gasPrice") or "0x0", 16) == 0
                                                   and t["from"].lower() == blk["miner"].lower())]  # skip system txs
    user = user[:PREFIX] if PREFIX else user
    raws = rpc.batch([("eth_getRawTransactionByHash", [t["hash"]]) for t in user])
    real = rpc.batch([("eth_getTransactionReceipt", [t["hash"]]) for t in user])
    with Fork(block=n - 1, port=8599) as fork:           # own port: the live simulator uses the default one
        fork.rpc("evm_setAutomine", [False])
        fork.rpc("evm_setNextBlockTimestamp", [int(blk["timestamp"], 16)])
        fork.rpc("anvil_setCoinbase", [blk["miner"]])
        fork.prepare_block_building()
        sent, refused = [], []
        for t, raw in zip(user, raws):
            try:
                sent.append((t, fork.send_raw(raw)))
            except RpcFailed as e:
                refused.append((t["type"], str(e)[:90]))
        fork.rpc("evm_mine", [])
        same = diff = missing = 0
        for (t, h), rr in zip(sent, [real[user.index(t)] for t, _ in sent]):
            try:
                rc = fork.receipt(h, timeout=5)
            except Exception:
                missing += 1
                continue
            if rc["status"] == rr["status"] and rc["gasUsed"] == rr["gasUsed"]:
                same += 1
            else:
                diff += 1
    types = sorted({t["type"] for t in user})
    print(f"block {n}: {len(user)} txs (types {','.join(types)}) -> identical {same}, different {diff}, "
          f"not mined {missing}, refused {len(refused)}" + (f"  e.g. {refused[0]}" if refused else ""))
    return same, len(user)


if __name__ == "__main__":
    print(f"hardfork = {PAPER['hardfork']}")
    tot_same = tot = 0
    for _ in range(N):
        blk = pick_blocks(1)[0]                         # a fresh block each time: free nodes keep state ~58 s
        t0 = time.time()
        try:
            s, n = replay(blk)
            print(f"   replay took {time.time() - t0:.1f} s")
            tot_same, tot = tot_same + s, tot + n
        except Exception as e:
            print(f"block {int(blk['number'], 16)}: replay error {str(e)[:150]}")
        time.sleep(5)                                   # spare the free nodes
    print(f"TOTAL identical receipts: {tot_same}/{tot}")
