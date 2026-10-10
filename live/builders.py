"""Backrun bundle submission. Every adapter builds the EXACT request LIVE would send (PAPER records it, LIVE posts it
through live/broadcast.py). Our transaction must not revert (empty revertingTxHashes), so a lost race or a failed
trade is simply not included and costs nothing.

  BlockRazorFree  - FREE, no subscription. For pending trades from the public mempool: a raw bundle
                    [their signed swap, our signed transaction] to BlockRazor's general RPC (https://bsc.blockrazor.xyz,
                    eth_sendMevBundle without a target hash). The builder is paid through our transaction's gas price.
  BlockRazor      - PAID private stream only: backrun of a private bundle by its hash, to the stream's own domain;
                    the bid is paid inside our transaction (ArbExecutorV2 calls proxyBid).

Request formats follow docs.blockrazor.io; the first real submission has not been made yet, so LIVE must start with
tiny limits and the first bundles must be checked by hand.
"""
import requests

from live import broadcast

FREE_ENDPOINT = "https://bsc.blockrazor.xyz"


class BuilderError(RuntimeError):
    pass


class Builder:
    name = "base"

    def __init__(self, base_url, token=""):
        self.url = base_url.rstrip("/")
        self.s = requests.Session()
        self.headers = {"Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def payload(self, trigger, raw_tx, max_block):
        raise NotImplementedError

    def request(self, trigger, raw_tx, max_block):
        """The exact HTTP request LIVE would send: {"url", "headers", "json"}. Built in PAPER and LIVE alike."""
        return {"url": self.url, "headers": dict(self.headers), "json": self.payload(trigger, raw_tx, max_block)}

    def post(self, req):
        """Send a request built by request(), through the broadcast gate. Raises on any error."""
        broadcast.check(req["json"]["method"])        # refuses unless a LIVE broadcast permit is active
        r = self.s.post(req["url"], json=req["json"], headers=req["headers"], timeout=3)
        j = r.json()
        err = j.get("error") or j.get("jsonerror")
        if err or "result" not in j:
            raise BuilderError(str(err or j)[:200])
        return j["result"]


class BlockRazor(Builder):
    """Paid private stream: backrun of a private bundle by its hash (one raw tx: ours)."""
    name = "blockrazor"

    def payload(self, trigger, raw_tx, max_block):
        if not trigger.get("hash"):
            raise BuilderError("no target bundle hash")
        return {"jsonrpc": "2.0", "id": 1, "method": "eth_sendMevBundle",
                "params": [{"hash": trigger["hash"], "txs": [raw_tx], "revertingTxHashes": [],
                            "maxBlockNumber": int(max_block)}]}


class BlockRazorFree(Builder):
    """Free general endpoint: raw bundle [their pending swap(s), our transaction]."""
    name = "blockrazor_free"

    def payload(self, trigger, raw_tx, max_block):
        theirs = [t.get("raw") for t in trigger.get("txs") or []]
        if not theirs or not all(theirs):
            raise BuilderError("trigger's signed transaction not available")
        return {"jsonrpc": "2.0", "id": 1, "method": "eth_sendMevBundle",
                "params": [{"txs": theirs + [raw_tx], "revertingTxHashes": [], "maxBlockNumber": int(max_block)}]}


ADAPTERS = {"blockrazor": BlockRazor, "blockrazor_free": BlockRazorFree}


def configured(urls, token=""):
    """Builders configured as BUILDER_URLS="name=url,..." that have an adapter."""
    out = []
    for u in urls:
        name, _, url = u.partition("=")
        cls = ADAPTERS.get(name.strip())
        if cls and url.strip():
            out.append(cls(url.strip(), token))
    return out


def for_trigger(trigger, builders):
    """The builder a LIVE send would use for this trigger: the free endpoint for public-mempool trades (always
    available, no credentials); for the paid private stream, BlockRazor at the stream's own domain."""
    if (trigger or {}).get("source") == "public":
        return BlockRazorFree(FREE_ENDPOINT)
    same = [b for b in builders if b.name == "blockrazor" and b.url == (trigger.get("endpoint") or "").rstrip("/")]
    return (same or [b for b in builders if b.name == "blockrazor"] or [None])[0]
