"""Local BSC fork (Anvil) with hard safety checks, plus the throwaway wallet that signs on it.

Safety (enforced in code, not just config):
  * LIVE_EXECUTION must be false and PAPER_EXECUTION true, or nothing is ever sent.
  * Every transaction goes through Fork.send_raw(), which refuses unless the endpoint is 127.0.0.1/localhost
    AND reports itself as Anvil. Mainnet RPC URLs are only ever passed to Anvil as its READ-only fork source.
  * The throwaway key lives in data/paper_wallet.key (owner-only permissions) and is never printed or logged.
"""
import os
import shutil
import subprocess
import time
from urllib.parse import urlparse

import requests
from eth_account import Account
from eth_utils import to_checksum_address

from common import DATA
from config import PAPER as CFG


class SafetyError(RuntimeError):
    pass


def check_paper_mode():
    if CFG["live_execution"]:
        raise SafetyError("LIVE_EXECUTION is enabled - refusing. This build only supports paper execution.")
    if not CFG["paper_execution"]:
        raise SafetyError("PAPER_EXECUTION is disabled.")


# ---------------------------------------------------------------- throwaway wallet
WALLET_FILE = DATA / "paper_wallet.key"


def load_wallet():
    """Throwaway account for the LOCAL fork only. Created once with os.urandom; never printed."""
    if not WALLET_FILE.exists():
        acct = Account.create()
        fd = os.open(WALLET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(acct.key.hex())
    try:
        os.chmod(WALLET_FILE, 0o600)
    except OSError:
        pass
    return Account.from_key(WALLET_FILE.read_text().strip())


# ---------------------------------------------------------------- fork
class RpcFailed(RuntimeError):
    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


class Fork:
    """An Anvil process forking BSC at `block` (None = latest), listening on 127.0.0.1 only."""

    _n = 0

    def __init__(self, block=None, port=None, fork_rpc=None):
        check_paper_mode()
        exe = CFG["anvil"] if os.path.exists(CFG["anvil"]) else shutil.which("anvil")
        if not exe:
            raise SafetyError("anvil not installed (Foundry) - paper execution unavailable on this machine")
        self.port = port or CFG["port"]
        self.url = f"http://127.0.0.1:{self.port}"
        self.block = block
        Fork._n += 1                       # rotate fork sources so no single free node is hammered
        self.source = fork_rpc or CFG["fork_rpcs"][Fork._n % len(CFG["fork_rpcs"])]
        args = [exe, "--fork-url", self.source, "--port", str(self.port), "--host", "127.0.0.1",
                "--silent", "--no-storage-caching", "--retries", "6", "--fork-retry-backoff", "500",
                "--order", "fifo",                 # keep replayed transactions in their original order
                "--hardfork", CFG["hardfork"],     # see PAPER["hardfork"] in config.py
                "--timeout", "20000"]
        if block is not None:
            args += ["--fork-block-number", str(block)]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.s = requests.Session()
        deadline = time.time() + 20
        while True:
            try:
                self.client = self.rpc("web3_clientVersion", [])
                break
            except Exception:
                if time.time() > deadline or self.proc.poll() is not None:
                    self.close()
                    raise RuntimeError("anvil did not start")
                time.sleep(0.2)
        self._assert_local()
        self.chain_id = int(self.rpc("eth_chainId", []), 16)
        if CFG["hardfork"] not in ("cancun", "shanghai", "paris", "london"):
            # Prague+ ends every block with calls to Ethereum's validator-request contracts (EIP-7002/7251), which BSC
            # does not have. Fetching them from the free node fails once the block's state has aged out ('missing
            # trie node'); a local no-op contract (STOP) gives the same result - no requests - without a fetch.
            for addr in ("0x00000961Ef480Eb55e80D19ad83579A64c007002", "0x0000BBdDc7CE488642fb579F8B00f3a590007251"):
                self.rpc("anvil_setCode", [addr, "0x00"])

    def _assert_local(self):
        host = urlparse(self.url).hostname
        if host not in ("127.0.0.1", "localhost"):
            raise SafetyError(f"refusing to use non-local endpoint {host}")
        if not str(self.client).lower().startswith("anvil"):
            raise SafetyError(f"endpoint is not Anvil ({self.client}) - refusing")

    def rpc(self, method, params):
        r = self.s.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                        timeout=60).json()
        if "error" in r:
            raise RpcFailed(r["error"])
        return r["result"]

    # ---- the ONLY ways a transaction leaves this process: both re-check paper mode + local Anvil ----
    def send_raw(self, raw_hex):
        check_paper_mode()
        self._assert_local()
        return self.rpc("eth_sendRawTransaction", [raw_hex])

    def send_tx(self, tx):
        """Unsigned transaction from an IMPERSONATED account (fork only, e.g. replaying a pending trade)."""
        check_paper_mode()
        self._assert_local()
        return self.rpc("eth_sendTransaction", [tx])

    def send(self, wallet, to, data, gas, gas_price, value=0):
        """Sign with the throwaway wallet and send to the LOCAL fork. Returns the receipt."""
        nonce = int(self.rpc("eth_getTransactionCount", [wallet.address, "pending"]), 16)
        tx = {"nonce": nonce, "gasPrice": int(gas_price), "gas": int(gas), "value": int(value),
              "data": data, "chainId": self.chain_id}
        if to:
            tx["to"] = to_checksum_address(to)
        signed = wallet.sign_transaction(tx)
        h = self.send_raw("0x" + signed.raw_transaction.hex().removeprefix("0x"))
        return self.receipt(h)

    def estimate_gas(self, sender, to, data, cap=15_000_000):
        """Gas the call needs on the fork (+25% headroom), or None if it would revert."""
        try:
            g = int(self.rpc("eth_estimateGas", [{"from": sender, "to": to, "data": data}]), 16)
            return min(int(g * 1.25) + 21_000, cap)
        except RpcFailed:
            return None

    def receipt(self, tx_hash, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.rpc("eth_getTransactionReceipt", [tx_hash])
            if r:
                return r
            time.sleep(0.1)
        raise RuntimeError(f"no receipt for {tx_hash}")

    def prepare_block_building(self):
        """Free nodes refuse historical lookups of a few special accounts (e.g. the zero address, which collects
        burns) that Anvil touches while assembling a block. Making them local avoids the remote lookup; their
        balances play no part in any swap."""
        for addr in ("0x0000000000000000000000000000000000000000",):
            self.rpc("anvil_setBalance", [addr, "0x0"])

    # ---- fake funds (only exist inside this fork) ----
    def set_native(self, addr, wei):
        self.rpc("anvil_setBalance", [addr, hex(wei)])

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
