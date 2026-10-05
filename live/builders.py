"""Backrun bundle submission.

BlockRazor (docs.blockrazor.io, "BSC RPC Orderflow Auction for Searchers"):
  * pending bundles come from the private-mempool stream (live/stream.py)
  * a backrun is sent with eth_sendMevBundle {hash: <target bundle hash>, txs: [<our ONE raw tx>], maxBlockNumber,
    revertingTxHashes: []} to the SAME regional domain the stream was read from
  * the bid is paid inside our transaction (ArbExecutorV2 calls proxyBid) - nothing extra is sent here
  * our tx must not revert (empty revertingTxHashes), so a lost race or a failed trade is simply not included

The request format follows the documentation; the first real submission has not been made yet, so LIVE must start
with tiny limits and the result of the first bundles must be checked by hand.
"""
import requests


class BuilderError(RuntimeError):
    pass


class Builder:
    name = "base"

    def send_backrun(self, target_hash, raw_tx, max_block):
        """Submit; return the builder's id for the bundle. Must raise on any error (never fail silently)."""
        raise NotImplementedError


class BlockRazor(Builder):
    name = "blockrazor"

    def __init__(self, base_url, token=""):
        self.url = base_url.rstrip("/")
        self.s = requests.Session()
        self.headers = {"Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def payload(self, target_hash, raw_tx, max_block):
        return {"jsonrpc": "2.0", "id": 1, "method": "eth_sendMevBundle",
                "params": [{"hash": target_hash, "txs": [raw_tx], "revertingTxHashes": [],
                            "maxBlockNumber": int(max_block)}]}

    def send_backrun(self, target_hash, raw_tx, max_block):
        if not target_hash:
            raise BuilderError("no target bundle hash")
        r = self.s.post(self.url, json=self.payload(target_hash, raw_tx, max_block), headers=self.headers, timeout=3)
        j = r.json()
        err = j.get("error") or j.get("jsonerror")
        if err or "result" not in j:
            raise BuilderError(str(err or j)[:200])
        return j["result"]


ADAPTERS = {"blockrazor": BlockRazor}


def configured(urls, token=""):
    """Builders that are both configured (BUILDER_URLS="name=url,...") and have an adapter."""
    out = []
    for u in urls:
        name, _, url = u.partition("=")
        cls = ADAPTERS.get(name.strip())
        if cls and url.strip():
            out.append(cls(url.strip(), token))
    return out
