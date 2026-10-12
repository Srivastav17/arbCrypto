"""Live web dashboard for the paper bots: http://localhost:8050

Started automatically by run_all.py; can also run alone: python dashboard.py
"""
import base64
import hmac
import json
import os
import statistics
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import ROOT, db, get_logger, get_state, init_db, strategy_days
from analysis_s6 import analyse
from s2_cross import cap_counts, rebalance_summary, robustness
from config import DEX as DEX_CFG, FUNDING, TRADING, USD_INR, XFUND

PORT = 8050
log = get_logger("dashboard")


def summary():
    c = db()
    now = time.time()
    started = float(get_state(c, "started_at", now))
    run_days = (now - started) / 86400

    bots = [{"name": r["strategy"], "age_s": now - r["ts"], "note": r["note"]}
            for r in c.execute("SELECT * FROM heartbeat ORDER BY strategy")]

    # 1. funding
    pos = [dict(r) for r in c.execute("SELECT * FROM funding_positions ORDER BY opened_at DESC")]
    realized = sum(p["pnl_usd"] or 0 for p in pos if p["status"] == "closed")
    unreal = sum(p["mtm_pnl_usd"] or 0 for p in pos if p["status"] == "open")
    funding = {
        "capital": FUNDING["capital_usd_per_exchange"] * 2,
        "open": sum(p["status"] == "open" for p in pos),
        "closed": sum(p["status"] == "closed" for p in pos),
        "funding_usd": sum(p["funding_usd"] for p in pos),
        "fees_usd": sum(p["fees_usd"] for p in pos),
        "pnl_usd": realized + unreal,
        "max_up_move": max((p["max_up_move"] for p in pos), default=0),
        "positions": [{
            "exchange": p["exchange"], "symbol": p["symbol"], "status": p["status"],
            "opened_at": p["opened_at"], "entry_apr": p["entry_apr"], "funding_usd": p["funding_usd"],
            "pnl_usd": p["pnl_usd"] if p["status"] == "closed" else p["mtm_pnl_usd"],
            "note": p["close_reason"] or "",
        } for p in pos[:20]],
    }

    # 2. cross-exchange
    # unconfirmed checks pile up fast, so aggregate in SQL and only load confirmed rows + the latest 25
    checks, n_conf = c.execute("SELECT COUNT(*), COALESCE(SUM(confirmed), 0) FROM cross_opps").fetchone()
    clean = [r["net_profit_usd"] for r in
             c.execute("SELECT net_profit_usd FROM cross_opps WHERE confirmed=1 AND flag=''")]
    recent = [dict(r) for r in c.execute("SELECT * FROM cross_opps ORDER BY ts DESC LIMIT 25")]
    cross = {
        "checks": checks, "confirmed": n_conf, "clean": len(clean),
        "flagged": n_conf - len(clean),
        "profit_usd": sum(clean),
        "rebal_paid": rebalance_summary(c)[0],
        "rebal_pending": rebalance_summary(c)[1],
        "price_pnl": rebalance_summary(c)[2],
        "capped": cap_counts(c)[0], "rejected": cap_counts(c)[1],
        "robust": robustness(c, strategy_days(c, "s2_cross")),
        "per_coin": sorted(({"symbol": k, **v} for k, v in
                            json.loads(get_state(c, "cross_inventory_summary") or "{}").items()),
                           key=lambda r: -r["trades"]),
        "median_usd": statistics.median(clean) if clean else 0,
        "top": [tuple(r) for r in c.execute(
            "SELECT symbol, COUNT(*) n FROM cross_opps WHERE confirmed=1 AND flag='' "
            "GROUP BY symbol ORDER BY n DESC LIMIT 6")],
        "recent": [{k: r[k] for k in ("ts", "symbol", "buy_ex", "sell_ex", "gross_top", "size_usd",
                                      "net_profit_usd", "confirmed", "flag", "requested_size_usd", "requested_net_usd",
                                      "cap_reason")} for r in recent],
    }

    # 3. liquidations
    liq_rows = [dict(r) for r in c.execute("SELECT * FROM liq_events ORDER BY ts DESC")]
    winners = Counter(r["tx_from"] for r in liq_rows)
    liq = {
        "count": len(liq_rows),
        "repay_usd": sum(r["repay_usd"] for r in liq_rows),
        "bonus_usd": sum(r["est_net_bonus_usd"] for r in liq_rows),
        "gas_usd": sum(r["gas_cost_usd"] for r in liq_rows),
        "bots": len(winners),
        "top": [(a, n) for a, n in winners.most_common(5)],
        "recent": [{k: r[k] for k in ("ts", "repay_market", "collateral_market", "repay_usd",
                                      "est_net_bonus_usd", "gas_cost_usd", "tx_from", "tx_hash")}
                   for r in liq_rows[:20]],
    }

    # 4. DEX
    eps = [dict(r) for r in c.execute("SELECT * FROM dex_episodes ORDER BY first_ts DESC")]
    hb = c.execute("SELECT note FROM heartbeat WHERE strategy='s4_dex'").fetchone()
    dex = {
        "scanner": hb["note"] if hb else "",
        "gaps": len(eps),
        "one_block": sum(e["blocks_open"] <= 1 for e in eps),
        "total_net_usd": sum(e["best_net_usd"] for e in eps),
        "median_net_usd": statistics.median(e["best_net_usd"] for e in eps) if eps else 0,
        "recent": [{k: e[k] for k in ("first_ts", "route", "blocks_open", "best_profit_usd", "gas_usd",
                                      "best_net_usd", "best_input_usd")} for e in eps[:20]],
    }
    # 5. Delta vs Binance/Bybit funding
    xp = [dict(r) for r in c.execute("SELECT * FROM xfund_positions ORDER BY opened_at DESC")]
    x_real = sum(p["pnl_usd"] or 0 for p in xp if p["status"] == "closed")
    x_open = sum(p["mtm_pnl_usd"] or 0 for p in xp if p["status"] == "open")
    xfund = {
        "capital": XFUND["capital_usd"],
        "open": sum(p["status"] == "open" for p in xp),
        "closed": sum(p["status"] == "closed" for p in xp),
        "funding_usd": sum(p["funding_usd"] for p in xp),
        "fees_usd": sum(p["fees_usd"] for p in xp),
        "pnl_usd": x_real + x_open,
        "max_leg_move": max((p["max_leg_move"] for p in xp), default=0),
        "positions": [{k: p[k] for k in ("coin", "base_ex", "other_ex", "delta_side", "status", "opened_at", "entry_apr",
                                         "cur_apr", "funding_usd", "max_leg_move", "close_reason")}
                      | {"pnl_usd": p["pnl_usd"] if p["status"] == "closed" else p["mtm_pnl_usd"]} for p in xp[:20]],
        "top": json.loads(get_state(c, "xfund_top", "[]")),
    }
    # 4. trade-size report + gap lifetime (Phase A)
    dex["sizes"] = [dict(r) for r in c.execute(
        "SELECT size_inr, COUNT(*) AS blocks, SUM(net_usd > 0) AS profitable, MAX(net_usd) AS best "
        "FROM dex_sizes GROUP BY size_inr ORDER BY size_inr")]
    dex["coverage"] = [dict(r) for r in c.execute(
        "SELECT status, COALESCE(SUM(to_block - from_block + 1), 0) AS blocks FROM dex_coverage GROUP BY status")]
    dex["min_gross"] = DEX_CFG["min_gross_usd"]
    dex["lifetime"] = [dict(r) for r in c.execute(
        "SELECT CASE WHEN blocks_open <= 1 THEN '1 block' WHEN blocks_open <= 3 THEN '2-3 blocks' "
        "WHEN blocks_open <= 10 THEN '4-10 blocks' ELSE '10+ blocks' END AS bucket, COUNT(*) AS n, "
        "MAX(best_gross_usd) AS best_gross FROM dex_gross_episodes WHERE complete = 1 "
        "GROUP BY bucket ORDER BY MIN(blocks_open)")]

    # 6. intra-block replay (Phase B)
    io = [dict(r) for r in c.execute("SELECT * FROM intra_opps ORDER BY id DESC")]
    nets = [r["net_usd"] for r in io]
    taken = [r["txs_open"] for r in io if r["txs_open"] is not None]
    size_best = {}
    for r in io:
        for k, v in json.loads(r["sizes"] or "{}").items():
            if v is not None:
                b = size_best.setdefault(k, {"profitable": 0, "best": None})
                b["profitable"] += v > 0
                b["best"] = v if b["best"] is None else max(b["best"], v)
    hb6 = c.execute("SELECT note FROM heartbeat WHERE strategy='s6_intrablock'").fetchone()
    intra = {
        "scanner": hb6["note"] if hb6 else "",
        "count": len(io), "total_net_usd": sum(nets),
        "median_net_usd": statistics.median(nets) if nets else 0,
        "same_block": sum(r["outcome"] == "closed same block" for r in io),
        "next_tx": sum(t == 1 for t in taken),
        "median_txs_open": statistics.median(taken) if taken else None,
        "sizes": size_best,
        "recent": [{k: r[k] for k in ("block", "tx_index", "route", "net_usd", "input_usd", "txs_open", "outcome",
                                      "tx_hash")} for r in io[:20]],
    }

    # 7. paper execution on the local fork (only EXECUTED rows count as paper profit)
    pe = [dict(r) for r in c.execute("SELECT * FROM paper_exec ORDER BY id DESC")]
    done = [r for r in pe if r["status"] == "EXECUTED"]
    attempted = [r for r in pe if r["status"] in ("EXECUTED", "REVERTED")]
    gas = [r["gas_used"] for r in done if r["gas_used"]]
    nets = [r["actual_net_usd"] for r in done]
    reasons = {}
    for r in pe:
        if r["status"] != "EXECUTED":
            k = f"{r['status']}: {(r['reason'] or '')[:60]}"
            reasons[k] = reasons.get(k, 0) + 1
    paper = {
        "detected": len(pe), "attempted": len(attempted), "executed": len(done),
        "reverted": sum(r["status"] == "REVERTED" for r in pe),
        "not_reproducible": sum(r["status"] == "STATE NOT REPRODUCIBLE" for r in pe),
        "skipped": sum(r["status"] == "SKIPPED" for r in pe),
        "pred_total": sum(r["pred_net_usd"] for r in done), "actual_total": sum(nets),
        "avg_net": statistics.mean(nets) if nets else 0, "median_net": statistics.median(nets) if nets else 0,
        "avg_gas": statistics.mean(gas) if gas else 0, "median_gas": statistics.median(gas) if gas else 0,
        "reasons": sorted(reasons.items(), key=lambda kv: -kv[1])[:8],
        "recent": [{k: r[k] for k in ("ts", "pair", "buy_dex", "sell_dex", "amount_in_usd", "pred_net_usd",
                                      "actual_net_usd", "gas_used", "status", "reason", "block", "tx_index")}
                   for r in pe[:25]],
    }

    analysis = analyse(c)
    free = free_pipeline(c)

    days = {k: strategy_days(c, k) for k in ("s1_funding", "s2_cross", "s3_liquidation", "s4_dex",
                                             "s5_delta_funding", "s6_intrablock")}
    c.close()
    return {"now": now, "started": started, "run_days": run_days, "days": days, "usd_inr": USD_INR,
            "bots": bots, "funding": funding, "cross": cross, "liq": liq, "dex": dex, "xfund": xfund,
            "intra": intra, "paper": paper, "analysis": analysis, "free": free}


def free_pipeline(c):
    """S6 on FREE public pending trades through the production PAPER path - ONLY data since that pipeline started
    (the multi-feed collector, 10 Oct). Nothing older is mixed in."""
    has = lambda t: c.execute("SELECT name FROM sqlite_master WHERE name=?", (t,)).fetchone()
    out = {"since": None, "hours": 0.0, "feeds": [], "unique": 0, "multi_share": 0.0, "router": 0, "decoded": 0,
           "touching": 0, "opps_feed": 0, "acc_n": 0, "acc_ok": 0, "s6": None, "recent": []}
    if not has("mempool_feed_window"):
        return out
    rs = TRADING["run_since"]                    # current measurement run only
    span = c.execute("SELECT MIN(ts - window_s), MAX(ts) FROM mempool_feed_window WHERE ts>=?", (rs,)).fetchone()
    if not span[0]:
        return out
    out["since"], out["hours"] = span[0], (span[1] - span[0]) / 3600
    for name, msgs, firsts, only, conn_s, disc, win_s in c.execute(
            "SELECT feed, SUM(msgs), SUM(firsts), SUM(only_here), SUM(connected_s), SUM(disconnects), SUM(window_s) "
            "FROM mempool_feed_window WHERE ts>=? GROUP BY feed ORDER BY SUM(firsts) DESC", (rs,)):
        lat = c.execute("SELECT lat_p50_ms, lat_p90_ms, lat_n FROM mempool_feed_window WHERE feed=? AND lat_n>0 "
                        "AND ts>=?", (name, rs)).fetchall()
        w = sum(x[2] for x in lat) or 1
        out["feeds"].append({"name": name, "msgs": msgs, "firsts": firsts, "only": only,
                             "p50": sum(x[0] * x[2] for x in lat) / w if lat else None,
                             "p90": sum(x[1] * x[2] for x in lat) / w if lat else None,
                             "uptime": (conn_s or 0) / max(win_s or 0, 1), "disconnects": disc})   # over MEASURED time
    m = c.execute("SELECT SUM(n_all), SUM(n_router), SUM(n_decoded), SUM(n_touching), SUM(n_opps), "
                  "SUM(CASE WHEN mask LIKE '%+%' THEN n_all END) FROM mempool_mask_window WHERE ts>=?", (rs,)).fetchone()
    out.update(unique=m[0] or 0, router=m[1] or 0, decoded=m[2] or 0, touching=m[3] or 0, opps_feed=m[4] or 0,
               multi_share=(m[5] or 0) / max(m[0] or 0, 1))
    if has("pending_accuracy"):
        a = c.execute("SELECT COUNT(*), SUM(rel_error < 1e-4) FROM pending_accuracy WHERE rel_error IS NOT NULL "
                      "AND ts>=?", (rs,)).fetchone()
        out["acc_n"], out["acc_ok"] = a[0] or 0, a[1] or 0
    if has("live_trades") and "plan_json" in {r[1] for r in c.execute("PRAGMA table_info(live_trades)")}:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM live_trades WHERE plan_json LIKE '%\"trigger_source\": \"public\"%' AND ts>=? "
            "ORDER BY id DESC", (rs,))]
        plans = [json.loads(r["plan_json"]) for r in rows]
        still = [p for p in plans if p.get("still_open_at_ready")]
        lat = sorted(p["ms_arrival_to_ready"] for p in plans if p.get("ms_arrival_to_ready") is not None)
        outcomes = Counter(r.get("outcome") or "pending / unknown" for r in rows)
        # the real test: our exact tx replayed behind the trigger in the block where the trigger actually landed
        paper_rows = [r for r in rows if r.get("land_status") == "SUCCEEDED"]
        untaken_rows = [r for r in paper_rows if r.get("outcome") != "taken by another bot"]
        untaken = len(untaken_rows)
        # taken by another bot, but our bid (+gas) beat everything that bot paid the builders (traced on a fork)
        outbid_rows = [r for r in paper_rows if r.get("outcome") == "taken by another bot" and r.get("outbid") == 1]
        traced = [r for r in rows if r.get("rival_status") == "TRACED"]
        out["s6"] = {"opps": len(rows), "would_trade": sum(r["would_trade"] for r in rows),
                     "still_open": len(still), "checked": sum(1 for p in plans if p.get("still_open_at_ready") is not None),
                     "lat_p50": lat[len(lat) // 2] if lat else None, "lat_p90": lat[int(0.9 * (len(lat) - 1))] if lat else None,
                     "untaken": untaken, "outcomes": outcomes.most_common(5),
                     "theoretical": sum(r["gross_usd"] - r["gas_usd"] for r in rows),
                     "paper": sum(r.get("land_net_usd") or 0 for r in untaken_rows), "paper_n": untaken,
                     "paper_any": sum(r.get("land_net_usd") or 0 for r in paper_rows), "paper_any_n": len(paper_rows),
                     "rival_traced": len(traced), "rival_outbid": sum(r["outbid"] or 0 for r in traced),
                     "rival_checks": Counter(r["rival_status"] for r in rows if r.get("rival_status")).most_common(),
                     "paper_outbid": sum(r.get("land_net_usd") or 0 for r in untaken_rows + outbid_rows),
                     "paper_outbid_n": untaken + len(outbid_rows),
                     "land": Counter(r.get("land_status") or "not yet checked" for r in rows).most_common(),
                     "sim": Counter(r.get("sim_status") or "not run" for r in rows).most_common()}
        out["recent"] = [{"ts": r["ts"], "route": r["route"], "trade_usd": r["trade_usd"], "gross_usd": r["gross_usd"],
                          "net_after_bid_usd": r["net_after_bid_usd"], "ms": p.get("ms_arrival_to_ready"),
                          "still_open": p.get("still_open_at_ready"), "outcome": r.get("outcome"),
                          "sim": r.get("land_status") or r.get("sim_status"), "would_trade": r["would_trade"]}
                         for r, p in list(zip(rows, plans))[:20]]
    s6 = out["s6"] or {}
    proven = out["hours"] >= 24 and s6.get("untaken", 0) > 0 and s6.get("paper", 0) > 0
    out["verdict"] = ("PROVEN on this data" if proven else
                      "NOT PROVEN yet - " + ("measuring (under 24 h); " if out["hours"] < 24 else "")
                      + ("no opportunity found yet" if not s6.get("opps") else
                         "no trade succeeded at the block where its trigger landed (untaken)" if not s6.get("untaken")
                         else "no positive paper profit")).rstrip("; ")
    return out


HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")       # 0.0.0.0 = reachable from outside (needs a password)
USER = os.environ.get("DASHBOARD_USER", "admin")
PASSWORD_FILE = os.environ.get("DASHBOARD_PASSWORD_FILE", "")


def load_password():
    if not PASSWORD_FILE:
        return ""
    with open(PASSWORD_FILE, encoding="utf-8") as f:
        return f.read().strip()


class Handler(BaseHTTPRequestHandler):
    expected = None                                         # "Basic <base64(user:password)>" or None (no login)

    def authorized(self):
        if self.expected is None:
            return True
        if hmac.compare_digest(self.headers.get("Authorization", ""), self.expected):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="arb dashboard"')
        self.end_headers()
        return False

    def do_GET(self):
        if not self.authorized():
            return
        if self.path.startswith("/api/summary"):
            body = json.dumps(summary()).encode()
            ctype = "application/json"
        elif self.path in ("/", "/index.html"):
            body = (ROOT / "dashboard.html").read_bytes()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    init_db()
    password = load_password()
    if HOST not in ("127.0.0.1", "localhost") and not password:
        raise SystemExit(f"refusing to serve the dashboard on {HOST} without a password (DASHBOARD_PASSWORD_FILE)")
    if password:
        Handler.expected = "Basic " + base64.b64encode(f"{USER}:{password}".encode()).decode()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    log.info("dashboard on http://%s:%d (%s)", HOST, PORT, "password protected" if password else "no login, local only")
    server.serve_forever()


if __name__ == "__main__":
    main()
