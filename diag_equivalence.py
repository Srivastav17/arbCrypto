"""Equivalence check: original Strategy 6 replay engine vs the new pending-trade path (live/stream.Backrunner).

Read-only on BSC; fork execution is LOCAL (Anvil, port 8548, fake funds). Nothing is sent to mainnet.

For live blocks, the S6 replay loop runs exactly as s4_dex.main() does (fetch_logs -> apply_log per transaction ->
evaluate(touched pairs)). For every transaction after which S6 sees a profitable gap, the SAME pre-transaction state
and the SAME transaction logs are given to Backrunner.on_bundle() as if they had arrived as a pending bundle.

  Mode A (logic):      Backrunner gets S6's own USD prices and gas cost -> every field must be identical.
  Mode B (as shipped): Backrunner uses its own inputs (post-trade USD prices, GAS_PRICE_GWEI) -> differences shown.
The best opportunities are then executed through the original paper executor on a local fork.

Usage: python diag_equivalence.py [minutes=10] [fork_executions=3]
"""
import os
import sys
import threading
import time

os.environ["ARB_LOG"] = "diag"

import s4_dex as s4  # noqa: E402
from common import Rpc  # noqa: E402
from config import BSC_RPC, BSC_RPC_CALLS, DEX, INTRA, PAPER, TRADING  # noqa: E402
from live import stream  # noqa: E402

FIELDS = ("route", "x", "input_usd", "amount_in", "mid_out", "amount_out", "gross_usd", "net_usd")


class FrozenTracker:
    """Stands in for PoolTracker: holds the S6 pre-transaction state (what the head state would be)."""

    def __init__(self, pools, index, pair_of, states, head, gas_usd):
        self.pools, self.index, self.pair_of = pools, index, pair_of
        self.states, self.head, self.gas_usd = states, head, gas_usd
        self.lock = threading.RLock()


def view(g):
    e = g["exec"]
    return {"route": g["route"], "x": e["x"], "input_usd": g["input_usd"], "amount_in": e["amount_in"],
            "mid_out": e["mid_out"], "amount_out": e["amount_out"], "gross_usd": g["gross_usd"],
            "net_usd": g["net_usd"], "gas_usd": e["gas_usd"]}


def same(a, b):
    return all((a[k] == b[k]) if isinstance(a[k], str) else abs(a[k] - b[k]) <= 1e-12 * max(1, abs(a[k]))
               for k in FIELDS)


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 10
    n_fork = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    calls, logs_rpc = Rpc(BSC_RPC_CALLS), Rpc(BSC_RPC)
    pools = s4.shared_pools(calls)
    index = {p["pair"].lower(): i for i, p in enumerate(pools.pools)}
    pair_of = [tuple(sorted((p["t0"], p["t1"]))) for p in pools.pools]
    addresses, chunk = list(index), INTRA["address_chunk"]
    rows, fork_queue = [], []
    end = time.time() + minutes * 60
    base_block = base_states = None
    while time.time() < end:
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
            # ---- identical to s4_dex.main(): prices + gas for the window, then every transaction in order ----
            px = s4.usd_prices(pools, base_states)
            gas_gwei = int(calls.call("eth_gasPrice", [], url=url), 16) / 1e9
            gas_usd = DEX["gas_units"] * gas_gwei * 1e-9 * px["WBNB"]
            logs, chunk = s4.fetch_logs(logs_rpc, addresses, base_block + 1, to, chunk)
            logs.sort(key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
            states = [dict(s) if s else None for s in base_states]
            i = 0
            while i < len(logs):
                blk, txi = int(logs[i]["blockNumber"], 16), int(logs[i]["transactionIndex"], 16)
                tx_hash, tx_logs, touched = logs[i]["transactionHash"], [], set()
                pre = [dict(s) if s else None for s in states]                     # state before this tx
                while i < len(logs) and int(logs[i]["blockNumber"], 16) == blk \
                        and int(logs[i]["transactionIndex"], 16) == txi:
                    k = index.get(logs[i]["address"].lower())
                    if k is not None and states[k] is not None:
                        s4.apply_log(pools, k, logs[i], states)
                        touched.add(pair_of[k])
                        tx_logs.append({"address": logs[i]["address"], "topics": logs[i]["topics"],
                                        "data": logs[i]["data"]})
                    i += 1
                if not touched:
                    continue
                fresh = s4.evaluate(pools, states, px, gas_usd, touched)              # <- S6
                for pair, lst in fresh.items():
                    prof = [g for g in lst if g["net_usd"] > 0]
                    if not prof:
                        continue
                    s6 = max(prof, key=lambda g: g["net_usd"])                       # paper executor's pick
                    bundle = {"hash": tx_hash, "txs": [{"hash": tx_hash, "logs": tx_logs}],
                              "nextBlockNumber": blk, "maxBlockNumber": blk}
                    # Mode A: same prices + gas as S6
                    real_up = s4.usd_prices
                    s4.usd_prices = lambda _p, _s: px
                    try:
                        a = stream.Backrunner(FrozenTracker(pools, index, pair_of, pre, blk - 1, gas_usd),
                                              lambda o: None, "x").on_bundle(bundle)
                    finally:
                        s4.usd_prices = real_up
                    # Mode B: as shipped (own prices, configured gas price)
                    live_gas = DEX["gas_units"] * TRADING["gas_price_gwei"] * 1e-9 * s4.usd_prices(pools, pre)["WBNB"]
                    b = stream.Backrunner(FrozenTracker(pools, index, pair_of, pre, blk - 1, live_gas),
                                          lambda o: None, "x").on_bundle(bundle)
                    pick = lambda opps: next((view(o["gap"]) for o in opps
                                              if tuple(sorted(o["gap"]["route"].split(" ")[0].split("/"))) == pair), None)
                    row = {"block": blk, "tx": txi, "pair": pair, "s6": view(s6), "A": pick(a), "B": pick(b),
                           "mint_burn": any(lg["topics"][0] in (s4.MINT, s4.BURN) for lg in tx_logs)}
                    rows.append(row)
                    fork_queue.append({"block": blk, "tx_index": txi, "tx_hash": tx_hash, "gap": s6,
                                       "detected_at": time.time(), "_row": row})
            base_states = pools.reserves(hex(to), url)
            s4.refresh_ticks(pools, base_states, hex(to), url)
            base_block = to
            print(f"block {to}: {len(rows)} opportunity(ies) compared so far", flush=True)
            # fork-execute the best fresh ones while the free node still has their state
            fork_queue.sort(key=lambda o: -o["gap"]["net_usd"])
            while fork_queue and n_fork > 0:
                o = fork_queue.pop(0)
                o["_row"]["fork"] = fork_execute(pools, o)
                n_fork -= 1
            fork_queue.clear()
        except Exception as e:
            print("window error:", e, flush=True)
            base_block = None
            time.sleep(5)
        time.sleep(INTRA["window_seconds"])
    report(rows)


def fork_execute(pools, opp):
    """Run the ORIGINAL paper executor on this opportunity (local fork, port 8548, fake funds)."""
    import sqlite3
    from paper import executor as px_mod
    from paper.fork import load_wallet
    PAPER["port"] = 8548
    pe = px_mod.PaperExecutor()
    pe.pools, pe.wallet = pools, load_wallet()
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(px_mod.SCHEMA)
    for col in ("block_ts", "detect_latency_s", "queue_s", "exec_latency_s"):
        conn.execute(f"ALTER TABLE paper_exec ADD COLUMN {col} REAL")
    try:
        pe.handle(conn, dict(opp))
    except Exception as e:
        return {"status": "ERROR", "reason": str(e)[:80]}
    r = conn.execute("SELECT status, reason, actual_net_usd, pred_net_usd FROM paper_exec").fetchone()
    return dict(r) if r else {"status": "none"}


def report(rows):
    print(f"\n{'=' * 110}\nCompared {len(rows)} profitable S6 opportunity(ies) (best route per transaction and pair)\n")
    a_ok = sum(1 for r in rows if r["A"] and same(r["s6"], r["A"]))
    a_missing = [r for r in rows if r["A"] is None]
    print(f"Mode A (same inputs):  identical {a_ok}/{len(rows)}   not produced by pending path: {len(a_missing)} "
          f"(of which tx added/removed v3 liquidity: {sum(r['mint_burn'] for r in a_missing)})")
    b_ok = sum(1 for r in rows if r["B"] and r["B"]["route"] == r["s6"]["route"]
               and abs(r["B"]["amount_in"] - r["s6"]["amount_in"]) <= 1e-9 * r["s6"]["amount_in"])
    print(f"Mode B (as shipped):   same route + same trade size {b_ok}/{len(rows)}; USD values / gas differ as listed\n")
    hdr = f"{'block/tx':<16}{'pair':<12}{'route (buy -> sell)':<46}{'size $':>10}{'gross $':>10}{'gas $':>8}{'net $':>9}"
    for r in rows[:25]:
        print(hdr)
        for tag in ("s6", "A", "B"):
            v = r[tag]
            if v is None:
                print(f"  {tag:<14}{'-':<12}NOT PRODUCED")
                continue
            route = v["route"].split(" ", 1)[1]
            print(f"  {tag + ' ' + str(r['block']) + '/' + str(r['tx']) if tag == 's6' else tag:<14}"
                  f"{'/'.join(r['pair']):<12}{route:<46}{v['input_usd']:>10.2f}{v['gross_usd']:>10.4f}"
                  f"{v['gas_usd']:>8.4f}{v['net_usd']:>9.4f}  in={v['amount_in']:.6g} {v['x']} mid={v['mid_out']:.6g}")
        if "fork" in r:
            f = r["fork"]
            print(f"  fork execution (original paper executor): {f.get('status')} "
                  f"actual net {f.get('actual_net_usd')} (predicted {f.get('pred_net_usd')}) {f.get('reason') or ''}")
        print(f"  Mode A identical: {bool(r['A'] and same(r['s6'], r['A']))}\n")


if __name__ == "__main__":
    main()
