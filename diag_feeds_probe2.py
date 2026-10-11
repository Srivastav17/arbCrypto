"""Probe keyless endpoints of SwiftNodes / Chainstack / NodeFlare for pending BSC transactions (read-only).
WebSocket: eth_subscribe newPendingTransactions. HTTP: eth_newPendingTransactionFilter + eth_getFilterChanges."""
import json
import time

import requests

from diag_feeds_probe import probe as ws_probe

WS = ["wss://rpc.swiftnodes.io/rpc/bsc", "wss://rpc.swiftnodes.io/ws/bsc", "wss://rpc.swiftnodes.io/bsc",
      "wss://ws.swiftnodes.io/bsc", "wss://rpc.nodeflare.app/bnb/ws/public", "wss://bsc-mainnet.core.chainstack.com",
      "wss://bsc-mainnet.chainstacklabs.com"]
HTTP = ["https://rpc.swiftnodes.io/rpc/bsc", "https://rpc.swiftnodes.io/bsc", "https://rpc.swiftnodes.io/rpc/bnb",
        "https://rpc.nodeflare.app/bnb/public", "https://bsc-mainnet.core.chainstack.com",
        "https://bsc-mainnet.chainstacklabs.com"]


def rpc(url, method, params):
    return requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=8).json()


def http_probe(url, seconds=30):
    try:
        head = rpc(url, "eth_blockNumber", [])
        if "result" not in head:
            return "no BSC RPC: " + str(head.get("error") or head)[:70]
        chain = int(rpc(url, "eth_chainId", []).get("result", "0x0"), 16)
        f = rpc(url, "eth_newPendingTransactionFilter", [])
        if "result" not in f:
            return f"chain {chain}, block {int(head['result'], 16)}; pending filter refused: {str(f.get('error'))[:60]}"
        fid, n, t0 = f["result"], 0, time.time()
        while time.time() - t0 < seconds:
            r = rpc(url, "eth_getFilterChanges", [fid])
            if "result" not in r:
                return f"chain {chain}; filter polling failed after {n}: {str(r.get('error'))[:60]}"
            n += len(r["result"])
            time.sleep(1)
        return f"chain {chain}: {n} pending hashes in {seconds}s ({n / seconds:.0f}/s) via filter polling"
    except Exception as e:
        return "FAILED: " + str(e)[:80]


if __name__ == "__main__":
    for u in WS:
        print(f"{u:<48} {ws_probe(u, 30)}", flush=True)
    for u in HTTP:
        print(f"{u:<48} {http_probe(u)}", flush=True)
