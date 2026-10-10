"""Run all paper-trading strategies (s4 also produces s6) + the dashboard (http://localhost:8050). Stop with Ctrl+C.

    python run_all.py              # all six
    python run_all.py s1 s2        # only some
"""
import sys
import threading
import time
import traceback

import dashboard
import s1_funding
import s2_cross
import s3_liquidation
import s4_dex
import s5_delta_funding
from common import get_logger, init_db

STRATEGIES = {
    "s1": s1_funding.main,
    "s2": s2_cross.main,
    "s3": s3_liquidation.main,
    "s4": s4_dex.main,
    "s5": s5_delta_funding.main,
}
log = get_logger("runner")
SINKS = []   # executors that receive every Strategy 6 opportunity (each gets its own copy)


def fan_out(opp):
    for submit in SINKS:
        submit(dict(opp))


def supervise(name, fn):
    while True:
        try:
            fn()
        except Exception:
            log.error("%s crashed, restarting in 30s\n%s", name, traceback.format_exc())
            time.sleep(30)


def start_paper_executor():
    """Paper execution of Strategy 6 opportunities on a LOCAL Anvil fork (never mainnet)."""
    from config import PAPER
    if not PAPER["paper_execution"] or PAPER["live_execution"]:
        log.info("paper executor disabled (PAPER_EXECUTION=%s, LIVE_EXECUTION=%s)",
                 PAPER["paper_execution"], PAPER["live_execution"])
        return
    try:
        from paper.executor import PaperExecutor
        ex = PaperExecutor()
    except Exception as e:   # e.g. anvil / eth-account not installed on this machine
        log.info("paper executor not started: %s", e)
        return
    import os
    import shutil
    if not (os.path.exists(PAPER["anvil"]) or shutil.which("anvil")):
        log.info("paper executor not started: anvil (Foundry) not installed")
        return
    SINKS.append(ex.submit)
    threading.Thread(target=supervise, args=("paper", ex.main), daemon=True).start()
    log.info("paper executor started (local fork only)")


def start_live_executor():
    """Strategy 6 production execution path (live/). Runs in PAPER and LIVE; only LIVE + TRADING_ENABLED can send."""
    from config import TRADING
    if TRADING["mode"] not in ("PAPER", "LIVE"):
        log.warning("live executor off: unknown TRADING_MODE=%s (use PAPER or LIVE)", TRADING["mode"])
        return
    from live.executor import LiveExecutor
    ex = LiveExecutor()
    SINKS.append(ex.submit)
    threading.Thread(target=supervise, args=("live", ex.main), daemon=True).start()
    if TRADING["bsc_wss"] and TRADING["stream_url"] and TRADING["stream_token"]:   # real-time backrun detection
        from live import stream
        threading.Thread(target=supervise, args=("stream", lambda: stream.run(ex.submit)), daemon=True).start()
    else:
        log.info("real-time stream off (needs BSC_WSS, BLOCKRAZOR_STREAM_URL, BLOCKRAZOR_TOKEN)")
    log.info("live executor started in %s mode (TRADING_ENABLED=%s)", TRADING["mode"], TRADING["enabled"])


def main():
    init_db()
    s4_dex.ON_DETECT = fan_out
    chosen = sys.argv[1:] or list(STRATEGIES)
    for name in chosen:
        threading.Thread(target=supervise, args=(name, STRATEGIES[name]), daemon=True, name=name).start()
        log.info("started %s", name)
    threading.Thread(target=supervise, args=("dashboard", dashboard.main), daemon=True).start()
    start_paper_executor()
    start_live_executor()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    main()
