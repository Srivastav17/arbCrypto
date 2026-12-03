# Crypto Arbitrage Lab

> **Paper-trading research system: test arbitrage strategies on live market data before risking any capital.**

## The problem

Crypto arbitrage looks profitable on a screenshot and often isn't once fees, gas, latency and faster bots are counted. Most people only learn that after losing money.

## The product call

Treat it as a research question, not a trading bot: run every strategy in **paper mode on live public data** (no accounts, no keys, no money), and measure what survives. The report is built to be honest. It counts only clean trades, flags suspicious gaps, shows who actually wins each opportunity, and gives no monthly projection until there is enough data.

## What it covers

Six strategies: funding-rate arbitrage, delta-neutral funding, cross-exchange spot arbitrage, DeFi liquidations (Venus), DEX-to-DEX arbitrage and on-chain route arbitrage on BSC. Includes a live dashboard, a SQLite results store and a local fork simulator for paper execution (never mainnet).

Built solo: strategy design, data pipeline, dashboard and reporting.

---

## Technical README


Paper-tests 6 strategies on **live public data** (the table lists the original four). No accounts, no API keys, no money.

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
