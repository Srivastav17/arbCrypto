"""Probe free BSC WebSocket endpoints: do they stream pending transactions, with full bodies? (read-only)
Usage: python diag_feeds_probe.py [seconds=30] [url ...]"""
import json
import sys
import time

import websocket

CANDIDATES = ["wss://bsc-rpc.publicnode.com", "wss://bsc.publicnode.com", "wss://bsc.drpc.org",
              "wss://bsc.callstaticrpc.com", "wss://bsc-mainnet.public.blastapi.io",
              "wss://bsc.blockpi.network/v1/ws/public", "wss://bsc.meowrpc.com", "wss://bnb.api.onfinality.io/public-ws",
              "wss://bsc-ws-node.nariox.org", "wss://binance.llamarpc.com", "wss://bsc.rpc.subquery.network/public",
              "wss://bsc-dataseed.bnbchain.org", "wss://rpc.ankr.com/bsc/ws", "wss://bsc.nodereal.io/ws"]


def probe(url, seconds):
    try:
        ws = websocket.create_connection(url, timeout=8)
        ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                            "params": ["newPendingTransactions", True]}))
        ack = json.loads(ws.recv())
        if "error" in ack:
            return "subscription refused: " + str(ack["error"])[:80]
        n = full = 0
        t0 = time.time()
        ws.settimeout(5)
        while time.time() - t0 < seconds:
            try:
                m = json.loads(ws.recv())
            except Exception:
                break
            if m.get("method") == "eth_subscription":
                n += 1
                full += isinstance(m["params"]["result"], dict)
        ws.close()
        dt = max(time.time() - t0, 1)
        return f"{n} pending in {dt:.0f}s ({n / dt:.0f}/s), full bodies {full}"
    except Exception as e:
        return "FAILED: " + str(e)[:80]


if __name__ == "__main__":
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 30
    for u in sys.argv[2:] or CANDIDATES:
        print(f"{u:<45} {probe(u, secs)}", flush=True)
