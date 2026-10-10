"""The ONLY gate through which anything can be sent to BSC mainnet or a block builder.

Every mainnet JSON-RPC request (common.Rpc) and every builder submission (live/builders.py) calls check() first.
A send method is refused - before any network I/O - unless a permit is active in the calling thread, and a permit is
only granted when:
  * the bot is in LIVE mode: TRADING_MODE=LIVE, TRADING_ENABLED=true and no kill file, re-checked at that moment, or
  * a human operator confirmed a one-off action by typing it (live/deploy.py contract deployment).
In PAPER mode no permit can be granted to the bot, so it cannot broadcast, whatever any other code does.
The local Anvil fork (paper/fork.py) never goes through common.Rpc and is separately locked to 127.0.0.1.
"""
import os
import threading
from contextlib import contextmanager

from config import TRADING as CFG

SEND_METHODS = frozenset({"eth_sendRawTransaction", "eth_sendTransaction", "eth_sendBundle", "eth_sendMevBundle",
                          "eth_sendPrivateTransaction", "eth_sendPrivateRawTransaction", "blxr_submit_bundle",
                          "blxr_tx", "bsc_private_tx", "mev_sendBundle"})

_local = threading.local()


class BroadcastRefused(RuntimeError):
    pass


def live_allowed():
    """(allowed, reason) - the bot may only broadcast in LIVE + enabled + no kill file."""
    mode = CFG["mode"]
    if mode != "LIVE":
        return False, f"TRADING_MODE={mode}"
    if not CFG["enabled"]:
        return False, "TRADING_ENABLED=false"
    if os.path.exists(CFG["kill_file"]):
        return False, "kill switch on"
    return True, ""


@contextmanager
def permit(purpose, operator_confirmed=False):
    """Allow sends inside this block (this thread only). Refuses unless live_allowed(), or a human typed a
    confirmation for a one-off operator action."""
    if not operator_confirmed:
        ok, why = live_allowed()
        if not ok:
            raise BroadcastRefused(f"{purpose}: broadcasting refused ({why})")
    prev = getattr(_local, "purpose", None)
    _local.purpose = purpose
    try:
        yield
    finally:
        _local.purpose = prev


def check(method):
    """Called before every outgoing request. Raises for a send method without an active permit."""
    if method in SEND_METHODS and getattr(_local, "purpose", None) is None:
        raise BroadcastRefused(f"{method} refused: no broadcast permit (TRADING_MODE={CFG['mode']})")
