"""The risk gate: the ONLY place that decides whether a real trade may be sent.

Every check is evaluated (no short-circuit), so SHADOW mode records exactly which rules would have stopped a trade.
Reasons come in two kinds:
  switch reasons - the system is not allowed to trade at all (mode, TRADING_ENABLED, kill switch, missing setup)
  trade reasons  - this particular trade breaks a limit (size, gas, profit after bid, age, daily loss, ...)
"would_trade" = no trade reasons: the trade itself is acceptable. "send" = would_trade AND no switch reasons.
"""
import os
from dataclasses import dataclass, field


@dataclass
class Decision:
    send: bool
    would_trade: bool
    switch_reasons: list = field(default_factory=list)
    trade_reasons: list = field(default_factory=list)
    numbers: dict = field(default_factory=dict)

    def summary(self):
        return "; ".join(self.trade_reasons + self.switch_reasons) or "all checks passed"


def kill_active(cfg):
    return os.path.exists(cfg["kill_file"])


def engage_kill(cfg, why):
    """Create the kill file. Trading stays off until a human deletes it."""
    os.makedirs(os.path.dirname(cfg["kill_file"]) or ".", exist_ok=True)
    with open(cfg["kill_file"], "a", encoding="utf-8") as f:
        f.write(f"{why}\n")


def decide(opp, cfg, now, daily_loss_usd, consecutive_failures, setup_missing, extra_reasons=()):
    """opp: the Strategy 6 opportunity dict. setup_missing: missing live components (contract, key, ...).
    extra_reasons: trade problems found by the caller (e.g. a pool the contract cannot flash-swap)."""
    g, e = opp["gap"], opp["gap"]["exec"]
    gross, gas = g["gross_usd"], e["gas_usd"]
    bid = max(gross, 0.0) * cfg["builder_bid_share"]
    net = gross - gas - bid
    age = now - opp["detected_at"]
    numbers = {"gross_usd": gross, "gas_usd": gas, "bid_usd": bid, "net_after_bid_usd": net,
               "trade_usd": g["input_usd"], "age_s": age}

    switch = []
    if cfg["mode"] != "LIVE":
        switch.append(f"TRADING_MODE={cfg['mode']}")
    if not cfg["enabled"]:
        switch.append("TRADING_ENABLED=false")
    if kill_active(cfg):
        switch.append("kill switch on")
    switch += [f"missing {m}" for m in setup_missing]

    trade = list(extra_reasons)
    if not (opp.get("trigger") or {}).get("hash"):
        trade.append("no pending trigger (post-block detection cannot backrun)")
    if age > cfg["max_opportunity_age_s"]:
        trade.append(f"opportunity is {age:.1f}s old (max {cfg['max_opportunity_age_s']:g}s)")
    if g["input_usd"] > cfg["max_trade_usd"]:
        trade.append(f"trade ${g['input_usd']:,.0f} > max ${cfg['max_trade_usd']:,.0f}")
    if gas > cfg["max_gas_usd"]:
        trade.append(f"gas ${gas:.3f} > max ${cfg['max_gas_usd']:.2f}")
    if net < cfg["min_net_profit_usd"]:
        trade.append(f"net after gas+bid ${net:.3f} < min ${cfg['min_net_profit_usd']:.2f}")
    if daily_loss_usd >= cfg["max_daily_loss_usd"]:
        trade.append(f"daily loss ${daily_loss_usd:.2f} reached limit ${cfg['max_daily_loss_usd']:.2f}")
    if consecutive_failures >= cfg["max_consecutive_failures"]:
        trade.append(f"{consecutive_failures} failures in a row")

    would = not trade
    return Decision(send=would and not switch, would_trade=would, switch_reasons=switch, trade_reasons=trade,
                    numbers=numbers)
