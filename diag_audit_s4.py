"""Audit of Strategy 4's stored data: lifetimes, size report, RPC errors, pool coverage."""
import re
import time
from collections import Counter

from common import DATA, db

c = db()
print("--- gross-gap episodes: longest ---")
for r in c.execute("SELECT route, first_block, last_block, blocks_open, best_gross_usd, best_net_usd "
                   "FROM dex_gross_episodes ORDER BY blocks_open DESC LIMIT 8"):
    print(f"  {r['route']:<50} blocks {r['first_block']}-{r['last_block']} ({r['blocks_open']})  "
          f"gross ${r['best_gross_usd']:.5f}  net ${r['best_net_usd']:.5f}")
print("--- gross-gap episodes: biggest ---")
for r in c.execute("SELECT route, blocks_open, best_gross_usd FROM dex_gross_episodes "
                   "ORDER BY best_gross_usd DESC LIMIT 5"):
    print(f"  {r['route']:<50} open {r['blocks_open']}  gross ${r['best_gross_usd']:.5f}")
print("--- dex_sizes ---")
for r in c.execute("SELECT size_inr, COUNT(*) n, COUNT(DISTINCT block) blocks, SUM(net_usd > 0) ok, MAX(net_usd) best "
                   "FROM dex_sizes GROUP BY size_inr"):
    print(f"  Rs {r['size_inr']:>7,}: rows {r['n']}  distinct blocks {r['blocks']}  profitable {r['ok']}  "
          f"best ${r['best']:.5f}")

log = (DATA / "logs" / "s4_dex.log").read_text(encoding="utf-8", errors="replace").splitlines()
starts = [i for i, line in enumerate(log) if "tracking" in line and "v3" in line]
recent = log[starts[-1]:] if starts else log
print("--- since last start:", recent[0][:19] if recent else "?", "---")
errs = Counter(re.sub(r".*cycle error: ", "", l)[:90] for l in recent if "cycle error" in l)
for e, n in errs.most_common(6):
    print(f"  {n:>4} x {e}")
hb = c.execute("SELECT note, ts FROM heartbeat WHERE strategy='s4_dex'").fetchone()
t0 = time.mktime(time.strptime(recent[0][:19], "%Y-%m-%d %H:%M:%S")) if recent else time.time()
m = re.search(r"scanned (\d+)", hb["note"])
mins = (hb["ts"] - t0) / 60
print(f"  heartbeat: {hb['note']}")
if m and mins > 0:
    print(f"  scanned {m.group(1)} blocks in ~{mins:.0f} min = {int(m.group(1)) / mins:.1f}/min "
          f"(BSC produces ~80/min at 0.75s blocks)")
for l in log:
    if "tracking" in l or "skip v3" in l:
        print("  ", l[20:140])
