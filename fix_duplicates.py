"""One-off cleanup: mark cross-exchange trades that were the same flickering gap as 'repeat'.

Before the episode-grace fix, a gap that dipped below fees for one poll and came back
was recorded as a new clean trade. Any clean trade on the same route within 120s of an
earlier clean trade is re-flagged so it no longer counts as profit.
"""
from common import db

GRACE = 120

c = db()
rows = c.execute("SELECT id, ts, symbol, buy_ex FROM cross_opps WHERE confirmed=1 AND flag='' "
                 "ORDER BY symbol, buy_ex, ts").fetchall()
last, dupes = {}, []
for r in rows:
    key = (r["symbol"], r["buy_ex"])
    if key in last and r["ts"] - last[key] <= GRACE:
        dupes.append(r["id"])
    last[key] = r["ts"]
c.executemany("UPDATE cross_opps SET flag='repeat' WHERE id=?", [(i,) for i in dupes])
c.commit()
print(f"re-flagged {len(dupes)} duplicate trade(s) as 'repeat'")
