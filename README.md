# Arbitrage paper-trading bot

Paper-tests 4 strategies on **live public data**. No accounts, no API keys, no money.

| # | Strategy | Data | What it records |
|---|---|---|---|
| 1 | Funding-rate arbitrage (long spot + short perp) | Binance + Bybit public API | Paper positions, real settled funding, fees, P&L |
| 2 | Cross-exchange spot arbitrage | Binance + Bybit order books | Gaps > fees, re-checked on real order-book depth after network delay |
| 3 | DeFi liquidations (Venus, BSC) | BSC blockchain | Every real liquidation: size, est. bonus, gas, **who won** |
| 4 | DEX-to-DEX arbitrage (PancakeSwap/BiSwap/ApeSwap) | BSC blockchain | Gaps profitable after fees + gas, and how fast they vanish |

## Commands (run inside this folder)

```
start-bot.bat                    start all 4 bots + dashboard in the background
http://localhost:8050            live dashboard (open in your browser)
stop-bot.bat                     stop them
.venv\Scripts\python report.py      full report (all time)
.venv\Scripts\python report.py 24   last 24 hours
```

Logs: `data\logs\*.log`. Data: `data\paper.db` (SQLite). Settings: `config.py`.

## Reading the results honestly

- **Monthly estimates** appear only after 1 day of data. Run 2-4 weeks before deciding anything.
- **Strategy 2**: only *clean* trades count. Gaps that stay open for minutes are flagged
  (usually frozen withdrawals or a different token with the same ticker).
  Real trading also needs money pre-funded on both exchanges.
- **Strategy 3**: this is the *total* money all liquidation bots shared. Look at how many
  different bots win - if 2-3 bots take most of it, a newcomer will struggle.
- **Strategy 4**: "if we had won ALL of them" is the ceiling. Gaps that vanish by the next
  block were taken by faster bots. Only v2-style pools are scanned, and the free node lets
  us sample roughly every other block.
- None of this includes Indian tax (30% on gains, 1% TDS, no loss set-off).

## Limits of the free setup

- The free BSC node keeps only ~1-2 hours of history, so strategies 3 + 4 record going
  forward. For more speed/history set a free NodeReal/QuickNode/Alchemy URL:
  `set BSC_RPC=https://...` and `set BSC_RPC_CALLS=https://...` before `start-bot.bat`.
- The laptop must stay on (and not sleep). For 24/7 runs move this folder to a small
  cloud server (1 vCPU / 1 GB, Singapore or Tokyo).

## Running on the AWS server (24/7)

Server: AWS EC2 `crypto-arbitrage-bot`, Singapore, t4g.small, Ubuntu 24.04, IP `YOUR_SERVER_IP`.
The bot runs as a system service (`arb-bot`) - it restarts on crashes and on reboot.

From the laptop (double-click):
```
server-dashboard.bat     opens the server's dashboard at http://localhost:8051 (keep the window open)
server-report.bat        prints the server's report
```
On the server (`ssh -i %USERPROFILE%\.ssh\YOUR_KEY.pem ubuntu@YOUR_SERVER_IP`):
```
sudo systemctl status arb-bot      is it running?
sudo systemctl restart arb-bot     restart after code changes
sudo systemctl stop arb-bot        stop
```
If the server is stopped and started in AWS, its public IP changes (no Elastic IP) -
update the IP in the two .bat files.

## Execution modes: PAPER (default) and LIVE

Strategy 6 runs ONE production path in both modes (`live/executor.py`): detection -> risk checks -> real account
nonce -> signed transaction -> exact BlockRazor request -> fork execution check of those exact bytes -> full record
in `live_trades`. The only step that differs is `dispatch()`: PAPER records "not sent", LIVE sends.
`live/broadcast.py` refuses every send (before any network I/O) unless LIVE is fully enabled.

Settings live in the systemd override `/etc/systemd/system/arb-bot.service.d/trading.conf` (then
`sudo systemctl daemon-reload && sudo systemctl restart arb-bot`):

| Setting | PAPER (now) | LIVE (later) |
|---|---|---|
| `TRADING_MODE` | `PAPER` | `LIVE` |
| `TRADING_ENABLED` | `false` | `true` |
| `EXECUTOR_KEYSTORE` / `EXECUTOR_PASSWORD_FILE` | set (unfunded hot key, `data/executor.*`) | same key, funded with a little BNB for gas |
| `ARB_CONTRACT` | predicted address (`python -m live.deploy plan --owner ...`) | the deployed contract |
| `ARB_OWNER` | cold wallet ADDRESS (optional in PAPER) | cold wallet address (owns the contract) |
| `BLOCKRAZOR_STREAM_URL`, `BLOCKRAZOR_TOKEN`, `BSC_WSS` | needed for real pending-trade PAPER | same |
| `FORK_RPC` | recommended: reliable paid HTTPS node | same |

Emergency stop in LIVE: create the kill file (`touch data/KILL`) or set `TRADING_ENABLED=false`.
Before enabling LIVE: `python -m live.readiness` must not say NOT READY.

Strategy 5 is PAPER only (`S5_MODE=LIVE` is refused): it has no exchange order path by decision.
