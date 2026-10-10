"""End-to-end PAPER rehearsal on live BSC: S6 detection -> production plan() -> dispatch() -> fork execution of the
exact signed transaction. Nothing is broadcast (TRADING_MODE is forced to PAPER and checked).

Needs EXECUTOR_KEYSTORE / EXECUTOR_PASSWORD_FILE / ARB_CONTRACT (the predicted address) in the environment.
Usage: python diag_paper_e2e.py [minutes=8] [max_simulations=6]
"""
import os
import sys
import time

os.environ["ARB_LOG"] = "diag"
os.environ["TRADING_MODE"] = "PAPER"
os.environ["TRADING_ENABLED"] = "false"

import s4_dex as s4  # noqa: E402
from common import Rpc, db  # noqa: E402
from config import BSC_RPC, BSC_RPC_CALLS, DEX, INTRA, TRADING  # noqa: E402
from live import broadcast  # noqa: E402
from live.executor import LiveExecutor  # noqa: E402
from live.simulate import Simulator  # noqa: E402
from live.wallet import load_executor  # noqa: E402


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 8
    max_sims = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    assert TRADING["mode"] == "PAPER" and not broadcast.live_allowed()[0], "refusing: not in PAPER"
    calls, logs_rpc = Rpc(BSC_RPC_CALLS), Rpc(BSC_RPC)
    pools = s4.shared_pools(calls)
    conn = db()
    LiveExecutor.migrate(conn)
    ex = LiveExecutor()
    ex.rpc, ex.pools = calls, pools
    ex.wallet = load_executor(TRADING["keystore"], TRADING["keystore_password_file"])
    sim = Simulator(pools)
    print(f"executor {ex.wallet.address}, contract {TRADING['contract']}, mode {TRADING['mode']}", flush=True)
    index = {p["pair"].lower(): i for i, p in enumerate(pools.pools)}
    pair_of = [tuple(sorted((p["t0"], p["t1"]))) for p in pools.pools]
    addresses, chunk = list(index), INTRA["address_chunk"]
    results, end = [], time.time() + minutes * 60
    base_block = base_states = None
    while time.time() < end and len(results) < max_sims:
        try:
            url = calls.url
            head = int(calls.call("eth_blockNumber", [], url=url), 16) - 3
            if base_block is None:
                base_states = pools.reserves(hex(head), url)
                s4.refresh_ticks(pools, base_states, hex(head), url, force=not pools.ticks)
                base_block = head
                time.sleep(INTRA["window_seconds"])
                continue
            to = min(head, base_block + INTRA["max_window_blocks"])
            # ---- identical to s4_dex.main() ----
            px = s4.usd_prices(pools, base_states)
            gas_gwei = int(calls.call("eth_gasPrice", [], url=url), 16) / 1e9
            gas_usd = DEX["gas_units"] * gas_gwei * 1e-9 * px["WBNB"]
            logs, chunk = s4.fetch_logs(logs_rpc, addresses, base_block + 1, to, chunk)
            logs.sort(key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
            states = [dict(s) if s else None for s in base_states]
            i, found = 0, []
            while i < len(logs):
                blk, txi = int(logs[i]["blockNumber"], 16), int(logs[i]["transactionIndex"], 16)
                tx_hash, touched = logs[i]["transactionHash"], set()
                while i < len(logs) and int(logs[i]["blockNumber"], 16) == blk \
                        and int(logs[i]["transactionIndex"], 16) == txi:
                    k = index.get(logs[i]["address"].lower())
                    if k is not None and states[k] is not None:
                        s4.apply_log(pools, k, logs[i], states)
                        touched.add(pair_of[k])
                    i += 1
                if touched:
                    for pair, lst in s4.evaluate(pools, states, px, gas_usd, touched).items():
                        prof = [g for g in lst if g["net_usd"] > 0]
                        if prof:
                            found.append({"block": blk, "tx_index": txi, "tx_hash": tx_hash, "detected_at": time.time(),
                                          "gap": max(prof, key=lambda g: g["net_usd"])})
            base_states = pools.reserves(hex(to), url)
            s4.refresh_ticks(pools, base_states, hex(to), url)
            base_block = to
            # ---- production path: plan -> dispatch -> record, then the fork execution check ----
            for opp in sorted(found, key=lambda o: -o["gap"]["net_usd"])[:2]:
                p = ex.plan(conn, opp, time.time())
                how, status, _ = ex.dispatch(p)
                row = ex.record(conn, p, how, status, "")
                res = sim.simulate(p, opp)
                conn.execute("UPDATE live_trades SET sim_status=?, sim_reason=?, sim_gas_used=?, sim_profit_tokens=?, "
                             "sim_net_usd=? WHERE id=?", (res["status"], res.get("reason", ""), res.get("gas_used"),
                                                         res.get("profit_tokens"), res.get("net_usd"), row))
                conn.commit()
                results.append((p, how, res))
                print(f"\n{p['route']}  block {p['block']} tx {p['tx_index']}\n"
                      f"  plan: size {p['amount_in']:.6g} {p['token_in']} (${p['trade_usd']:.2f}), expected out "
                      f"{p['expected_amount_out']:.6g}, gross ${p['gross_usd']:.4f}, gas ${p['gas_usd']:.4f}, "
                      f"net ${p['net_after_bid_usd']:.4f}\n"
                      f"  tx: nonce {p['nonce']}, {p['gas_price_wei'] / 1e9:g} gwei, gas limit {p['gas_limit']:,}, "
                      f"hash {p['tx_hash'][:18]}..., would_trade={p['would_trade']} "
                      f"({'; '.join(p['trade_reasons']) or 'ok'})\n"
                      f"  dispatch: {how}\n"
                      f"  fork execution of the exact bytes: {res['status']} gas {res.get('gas_used')} profit "
                      f"{res.get('profit_tokens')} {p['token_in']} (expected {p['expected_amount_out'] - p['amount_in']:.6g})"
                      f" net ${res.get('net_usd')}\n  notes: {res.get('reason')}", flush=True)
        except Exception as e:
            print("window error:", e, flush=True)
            base_block = None
            time.sleep(5)
        time.sleep(INTRA["window_seconds"])
    ok = [r for r in results if r[2]["status"] == "SUCCEEDED"]
    print(f"\n{len(results)} planned, {len(ok)} executed successfully on the fork, "
          f"{sum(r[2]['status'] == 'REVERTED' for r in results)} reverted, "
          f"{sum(r[2]['status'] == 'NOT REPRODUCIBLE' for r in results)} not reproducible; sent: 0")


if __name__ == "__main__":
    main()
