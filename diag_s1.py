"""Diagnostic: break each strategy-1 position's P&L into its parts, using live prices."""
import time

import requests

from common import db
from config import FUNDING as CFG

c = db()
s = requests.Session()
rows = c.execute("SELECT * FROM funding_positions ORDER BY id").fetchall()
for p in rows:
    sym = p["symbol"]
    if p["exchange"] == "binance":
        sp = s.get("https://api.binance.com/api/v3/ticker/bookTicker", params={"symbol": sym}).json()
        pp = s.get("https://fapi.binance.com/fapi/v1/ticker/bookTicker", params={"symbol": sym}).json()
        sb, sa, pb, pa = (float(sp["bidPrice"]), float(sp["askPrice"]), float(pp["bidPrice"]),
                          float(pp["askPrice"]))
    else:
        sp = s.get("https://api.bybit.com/v5/market/tickers",
                   params={"category": "spot", "symbol": sym}).json()["result"]["list"][0]
        pp = s.get("https://api.bybit.com/v5/market/tickers",
                   params={"category": "linear", "symbol": sym}).json()["result"]["list"][0]
        sb, sa, pb, pa = (float(sp["bid1Price"]), float(sp["ask1Price"]), float(pp["bid1Price"]),
                          float(pp["ask1Price"]))
    q = p["qty"]
    fee = CFG["fees"][p["exchange"]]
    spot_leg = q * (sb - p["spot_entry"])
    perp_leg = q * (p["perp_entry"] - pa)
    exit_fees = q * (sb * fee["spot"] + pa * fee["perp"])
    spread_cost = q * ((sa - sb) + (pa - pb))
    print(f"{p['exchange']:<8}{sym:<10} {p['status']:<6} age {(time.time() - p['opened_at']) / 3600:5.1f}h | "
          f"hedge {spot_leg + perp_leg:+.3f} (spot {spot_leg:+.3f}, perp {perp_leg:+.3f}) | "
          f"funding {p['funding_usd']:+.4f} | entry fees -{p['fees_usd']:.3f} | exit fees -{exit_fees:.3f} | "
          f"spread now {spread_cost:.3f} | mtm {p['mtm_pnl_usd']:+.3f} | "
          f"entry basis {(p['perp_entry'] / p['spot_entry'] - 1) * 100:+.3f}% now {(pa / sb - 1) * 100:+.3f}%")
n, tot = c.execute("SELECT COUNT(*), COALESCE(SUM(amount_usd), 0) FROM funding_payments").fetchone()
print(f"funding payments recorded: {n}, total ${tot:.4f}")
