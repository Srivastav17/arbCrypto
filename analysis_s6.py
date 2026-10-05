"""Strategy 6/7 analysis shared by the dashboard and the report.

Three kinds of numbers are kept strictly apart:
  THEORETICAL OPPORTUNITY - gaps Strategy 6 saw (best route per opportunity, if we had been first)
  PAPER PROFIT            - trades that actually executed on a LOCAL fork (fake funds, no competition)
  REALIZED PROFIT         - real BSC transactions: NOT MEASURED (live execution is disabled)
"""
import json
import math
import statistics

from config import USD_INR

BLOCK_S = 0.45   # BSC block time, measured
SIZES_INR = [1000, 5000, 10000, 25000, 50000, 100000]


def pctl(vals, q):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    return vals[min(len(vals) - 1, max(0, math.ceil(q * len(vals)) - 1))]


def analyse(c, since=0):
    rows = [dict(r) for r in c.execute("SELECT * FROM intra_opps WHERE ts>=? ORDER BY id", (since,))]
    # ---- 1. unique opportunities: one swap (block, tx) on one token pair = one opportunity ----
    uniq = {}
    for r in rows:
        key = (r["block"], r["tx_index"], r["route"].split(" ")[0])
        if key not in uniq or r["net_usd"] > uniq[key]["net_usd"]:
            uniq[key] = r
    best = list(uniq.values())
    theoretical = sum(r["net_usd"] for r in best)

    # ---- 2. race: how long the gap lived, who closed it ----
    closed = [r for r in best if r["txs_open"] is not None]
    race = {
        "same_block": sum(r["outcome"] == "closed same block" for r in best),
        "next_tx": sum(r["txs_open"] == 1 for r in closed),
        "median_txs_open": statistics.median([r["txs_open"] for r in closed]) if closed else None,
        "median_blocks_open": statistics.median([(r["closed_block"] or r["block"]) - r["block"] for r in best
                                                 if r["closed_block"]]) if best else None,
    }

    # ---- 3. capital: optimal size per opportunity + value capturable with a cap (no looping) ----
    inputs = [r["input_usd"] for r in best]
    ladder = []
    for inr in SIZES_INR + [None]:
        cap = None if inr is None else inr / USD_INR
        value = 0.0
        fits = 0
        for r in best:
            if cap is None or r["input_usd"] <= cap:
                fits += 1
                value += max(r["net_usd"], 0)
                continue
            sizes = json.loads(r["sizes"] or "{}")
            vals = [v for k, v in sizes.items() if v is not None and int(k) / USD_INR <= cap]
            value += max(max(vals, default=0.0), 0.0)        # best fixed size we could afford
        ladder.append({"cap_inr": inr, "cap_usd": cap, "fits": fits, "value": value})

    # ---- 4. paper execution + latency ----
    pe = [dict(r) for r in c.execute("SELECT * FROM paper_exec WHERE ts>=?", (since,))]
    executed = [r for r in pe if r["status"] == "EXECUTED"]
    attempted_keys = {(r["block"], r["tx_index"], r["pair"]) for r in pe if r["status"] != "SKIPPED"}
    det = [r["detect_latency_s"] for r in pe if r.get("detect_latency_s") is not None and r["status"] != "SKIPPED"]
    exe = [r["exec_latency_s"] for r in pe if r.get("exec_latency_s") is not None]
    que = [r["queue_s"] for r in pe if r.get("queue_s") is not None]
    # would the gap still have been open when WE (in real time) could have acted?
    survived = None
    if det:
        lag_blocks = statistics.median(det) / BLOCK_S
        survived = sum(1 for r in best if r["closed_block"] is None
                       or r["closed_block"] - r["block"] >= lag_blocks)
    paper_profit = sum(r["actual_net_usd"] for r in executed)
    funnel = [
        ("Raw routes detected (Strategy 6)", len(rows), "measured"),
        ("Unique opportunities (best route each)", len(best), "measured"),
        ("Sent to the paper executor", len(attempted_keys), "measured"),
        ("Recreated on the fork (state reproducible)", sum(r["status"] in ("EXECUTED", "REVERTED") for r in pe),
         "measured"),
        ("Paper-executed successfully", len(executed), "measured"),
        ("Paper-profitable after gas", sum(r["actual_net_usd"] > 0 for r in executed), "measured"),
        ("Submitted to BSC", 0, "NOT MEASURED - live execution disabled"),
        ("Included in a block", None, "NOT MEASURED"),
        ("Successful on BSC", None, "NOT MEASURED"),
        ("Realized profitable", None, "NOT MEASURED"),
    ]
    return {
        "raw_routes": len(rows), "unique": len(best), "theoretical_usd": theoretical,
        "median_unique_usd": statistics.median([r["net_usd"] for r in best]) if best else 0,
        "top2_share": (sum(sorted((r["net_usd"] for r in best), reverse=True)[:2]) / theoretical) if theoretical else 0,
        "race": race,
        "size_p50": pctl(inputs, 0.5), "size_p90": pctl(inputs, 0.9), "size_p99": pctl(inputs, 0.99),
        "ladder": ladder,
        "paper_profit_usd": paper_profit, "paper_pred_usd": sum(r["pred_net_usd"] for r in executed),
        "paper_executed": len(executed),
        "latency": {"detect_p50": pctl(det, 0.5), "detect_p90": pctl(det, 0.9),
                    "queue_p50": pctl(que, 0.5), "queue_p90": pctl(que, 0.9),
                    "exec_p50": pctl(exe, 0.5), "exec_p90": pctl(exe, 0.9), "submit": None},
        "survived": survived,
        "funnel": funnel,
        "realized_usd": None,
    }
