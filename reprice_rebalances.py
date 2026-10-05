"""One-off: archive rebalances costed at the old flat $2 and let strategy 2 replay its trades with real fees."""
from common import db, init_db

init_db()
c = db()
c.execute("CREATE TABLE IF NOT EXISTS cross_rebalances_v1 AS SELECT * FROM cross_rebalances WHERE 0")
n = c.execute("INSERT INTO cross_rebalances_v1 SELECT * FROM cross_rebalances").rowcount
c.execute("DELETE FROM cross_rebalances")
c.execute("DELETE FROM state WHERE k IN ('cross_inventory', 'cross_inventory_start', 'cross_inventory_summary')")
c.commit()
print(f"archived {n} old rebalance row(s); inventory will be replayed with real fees on start")
