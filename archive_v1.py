"""One-off: move strategy 4/6 measurements taken with the old sampled engine into *_v1 tables."""
from common import db, init_db

init_db()
c = db()
for t in ("dex_sizes", "dex_gross_episodes", "dex_episodes", "intra_opps"):
    c.execute(f"CREATE TABLE IF NOT EXISTS {t}_v1 AS SELECT * FROM {t} WHERE 0")
    n = c.execute(f"INSERT INTO {t}_v1 SELECT * FROM {t}").rowcount
    c.execute(f"DELETE FROM {t}")
    print(f"archived {n} row(s) from {t}")
c.execute("DELETE FROM state WHERE k IN ('started_at:s4_dex', 'started_at:s6_intrablock')")
c.commit()
