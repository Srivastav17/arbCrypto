"""PAPER-vs-LIVE validation report. LIVE must not be enabled while this report says NOT READY.

    python -m live.readiness            # runs the offline equivalence + guard tests and reads the production records

Sections: execution path (what PAPER and LIVE run), identical components, intentional differences, equivalence
results (tests + production fork executions), discrepancies flagged as BUGS, setup status, untested components.
"""
import json
import os
import subprocess
import sys
import time

from common import Rpc, db
from config import BSC_RPC_CALLS, TRADING as CFG
from live import broadcast
from live.executor import LiveExecutor

PATH = [
    ("market data", "s4_dex.main(): eth_getLogs replay of every block | live/stream.py: WebSocket logs + BlockRazor "
                    "pending stream"),
    ("state reconstruction", "s4_dex.apply_log() (both sources)"),
    ("opportunity / direction / pools", "s4_dex.evaluate() -> best_arb() (both sources)"),
    ("size / price / DEX fees / price impact", "s4_dex.best_arb(), route_profit(), Pools.swap(), v3_walk()"),
    ("gas / bid / net / minimum profit", "live/risk.decide(); live/executor.plan()"),
    ("risk checks", "live/risk.decide(): size, gas, net, age, daily loss, failures, setup, trigger"),
    ("transaction construction", "live/executor.plan(): execute_v2_data(), real account nonce, sign_transaction()"),
    ("builder request", "live/builders.BlockRazor.request() (exact bundle request body)"),
    ("execution check", "live/simulate.py: the exact signed bytes on a local fork, backrun position"),
    ("lifecycle", "live/executor.record() + reconcile(); live_trades.plan_json"),
]
DIFFERENCES = [
    "dispatch(): PAPER records 'not sent'; LIVE posts the planned request via live/broadcast.permit() "
    "(only with TRADING_MODE=LIVE, TRADING_ENABLED=true, no kill file)",
    "reconcile(): only LIVE has sent bundles to look up on chain",
]
UNTESTED = [
    "BlockRazor bundle submission against the real endpoint (format from docs; tested only against a local fake "
    "server) - needs a subscription; first LIVE bundles must be checked by hand",
    "BlockRazor private stream data (format from docs; tested with synthetic bundles) - needs a subscription",
    "real pending trades on the fork: the state-change path is tested with a locally generated swap "
    "(live/tests/test_pending_e2e.py); real stream state changes need a subscription",
    "bid payment to the REAL BlockRazor proxyBid contract (tested only with a mock auction contract)",
    "ArbExecutorV2 on mainnet: not deployed; no external security review",
    "fork execution checks depend on the fork source: free public nodes refuse or drop older state (seen as "
    "'no receipt' / 'anvil did not start') -> set FORK_RPC to a reliable paid node; EIP-7702 transactions are "
    "rejected (--hardfork cancun); such checks are recorded as NOT REPRODUCIBLE",
    "S5: no LIVE order path exists (paper only by decision); S5 PAPER cannot rehearse LIVE order submission",
]


def run_tests():
    r = subprocess.run([sys.executable, "-m", "live.tests.test_live"], capture_output=True, text=True,
                       env=dict(os.environ, ARB_LOG="live_tests"))
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith(("PASS", "FAIL"))]
    return r.returncode == 0, lines


def production(conn):
    if not conn.execute("SELECT name FROM sqlite_master WHERE name='live_trades'").fetchone():
        return None
    cols = {r[1] for r in conn.execute("PRAGMA table_info(live_trades)")}
    if "plan_json" not in cols:
        return None
    rows = conn.execute("SELECT * FROM live_trades WHERE plan_json IS NOT NULL").fetchall()
    out = {"plans": len(rows), "would_trade": sum(r["would_trade"] for r in rows),
           "signed": sum(1 for r in rows if r["signed_tx_hash"]), "sent": sum(r["sent"] for r in rows),
           "sim": {}, "bugs": []}
    for r in rows:
        if r["sim_status"]:
            out["sim"][r["sim_status"]] = out["sim"].get(r["sim_status"], 0) + 1
        if r["sent"] and r["mode"] != "LIVE":
            out["bugs"].append(f"row {r['id']}: sent while mode={r['mode']}")
        if r["sim_status"] == "REVERTED":
            out["bugs"].append(f"row {r['id']} {r['route']}: exact transaction REVERTED on the fork "
                               f"({(r['sim_reason'] or '')[:80]})")
        if r["sim_status"] == "SUCCEEDED" and r["sim_profit_tokens"] is not None:
            p = json.loads(r["plan_json"])
            expect = p["expected_amount_out"] - p["amount_in"]
            if expect > 0 and abs(r["sim_profit_tokens"] - expect) / expect > 1e-3:
                out["bugs"].append(f"row {r['id']} {r['route']}: fork profit {r['sim_profit_tokens']:.6g} vs "
                                   f"planned {expect:.6g} {p['token_in']} (>0.1% apart)")
    return out


def setup_status():
    s = {"TRADING_MODE": CFG["mode"], "TRADING_ENABLED": CFG["enabled"],
         "kill file": os.path.exists(CFG["kill_file"]), "contract (ARB_CONTRACT)": CFG["contract"] or "not set",
         "owner (ARB_OWNER)": CFG["owner"] or "not set", "executor keystore": bool(CFG["keystore"]),
         "builder": ", ".join(LiveExecutor.builder_urls()) or "not set",
         "pending stream (BLOCKRAZOR_STREAM_URL)": CFG["stream_url"] or "not set",
         "stream token (BLOCKRAZOR_TOKEN)": bool(CFG["stream_token"]),
         "WebSocket RPC (BSC_WSS)": bool(CFG["bsc_wss"]),
         "fork source (FORK_RPC)": os.environ.get("FORK_RPC") or "free public nodes (unreliable)",
         "real-time pending path active": bool(CFG["bsc_wss"] and CFG["stream_url"] and CFG["stream_token"])}
    try:
        r = Rpc(BSC_RPC_CALLS)
        if CFG["contract"]:
            code = r.call("eth_getCode", [CFG["contract"], "latest"])
            s["contract deployed on mainnet"] = code not in ("0x", "0x0", "")
        if CFG["keystore"] and CFG["keystore_password_file"]:
            from live.wallet import load_executor
            a = load_executor(CFG["keystore"], CFG["keystore_password_file"]).address
            s["executor address"] = a
            s["executor BNB (mainnet)"] = int(r.call("eth_getBalance", [a, "latest"]), 16) / 1e18
    except Exception as e:
        s["chain check"] = f"failed: {e}"
    return s


def s5_status(conn):
    from config import XFUND
    out = {"S5_MODE": XFUND["mode"] + ("" if XFUND["mode"] == "PAPER" else " (refused - PAPER only)")}
    if conn.execute("SELECT name FROM sqlite_master WHERE name='s5_paper_log'").fetchone():
        out["paper log events"] = dict(conn.execute("SELECT event, COUNT(*) FROM s5_paper_log GROUP BY 1").fetchall())
    r = conn.execute("SELECT status, COUNT(*), ROUND(SUM(funding_usd), 2), ROUND(SUM(fees_usd), 2), "
                     "ROUND(SUM(COALESCE(pnl_usd, mtm_pnl_usd)), 2) FROM xfund_positions GROUP BY 1").fetchall()
    out["positions (status, n, funding, fees, P&L)"] = [tuple(x) for x in r]
    return out


def main():
    print(f"S6 PAPER-vs-LIVE VALIDATION REPORT - {time.strftime('%Y-%m-%d %H:%M')}\n")
    print("1. Execution path (PAPER and LIVE run the SAME functions):")
    for step, where in PATH:
        print(f"   {step:<40} {where}")
    print("\n2. Intentional differences between PAPER and LIVE:")
    for d in DIFFERENCES:
        print(f"   - {d}")
    ok, lines = run_tests()
    print(f"\n3. Equivalence + safety tests (live/tests/test_live.py): {'ALL PASS' if ok else 'FAILURES'}")
    for ln in lines:
        print(f"   {ln[:150]}")
    allowed, why = broadcast.live_allowed()
    print(f"\n   broadcast permit available right now: {allowed} ({why or 'LIVE enabled'})")
    prod = production(db())
    print("\n4. Production PAPER records (live_trades):")
    if prod is None:
        print("   none yet (the new executor has not run on this database)")
    else:
        print(f"   plans {prod['plans']}, would trade {prod['would_trade']}, signed {prod['signed']}, sent {prod['sent']}")
        print(f"   fork execution of the exact transactions: {prod['sim'] or 'none yet'}")
    bugs = (prod or {}).get("bugs", [])
    print(f"\n5. Discrepancies flagged as BUGS: {len(bugs)}")
    for b in bugs[:20]:
        print(f"   BUG? {b}")
    print("\n6. Setup:")
    for k, v in setup_status().items():
        print(f"   {k:<30} {v}")
    print("\n   S5 (paper only - no order path by decision):")
    for k, v in s5_status(db()).items():
        print(f"   {k:<30} {v}")
    print("\n7. Components NOT yet exercised end to end (each needs its own validation before LIVE):")
    for u in UNTESTED:
        print(f"   - {u}")
    ready = ok and not bugs and not UNTESTED and prod and prod["sim"].get("SUCCEEDED")
    print(f"\nVERDICT: {'READY FOR A SMALL, SUPERVISED LIVE TEST' if ready else 'NOT READY FOR LIVE'}")


if __name__ == "__main__":
    main()
