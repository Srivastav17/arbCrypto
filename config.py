"""Settings for all four paper-trading strategies. No API keys or accounts needed."""
import os

USD_INR = 88.0  # only used for display in reports

# ---------- 1. Funding-rate arbitrage (long spot + short perp, same exchange) ----------
FUNDING = {
    "poll_seconds": 60,
    "capital_usd_per_exchange": 600,   # paper capital per exchange (~Rs 53k)
    "max_positions": 3,                # notional per position = capital / (2 * max_positions)
    "min_perp_volume_usd": 5_000_000,  # 24h perp volume filter (positions are only $100)
    "entry_apr": 0.08,                 # enter when predicted funding >= 8% APR
    "exit_apr": 0.0,                   # exit only when funding turns negative ...
    "exit_confirmations": 30,          # ... for 30 checks in a row (~30 min) - avoids paying fees to churn
    "expected_hold_hours": 720,        # cash-and-carry is held for weeks: 30 days of funding must beat costs
    "fees": {                          # taker fees (regular VIP0 accounts)
        "binance": {"spot": 0.0010, "perp": 0.0005},
        "bybit":   {"spot": 0.0010, "perp": 0.00055},
    },
}

# ---------- 2. Cross-exchange spot arbitrage (Binance vs Bybit) ----------
CROSS = {
    "poll_seconds": 2,
    "fees": {"binance": 0.0010, "bybit": 0.0010},  # spot taker fees
    "min_volume_usd": 100_000,         # 24h volume on each side
    "trade_sizes_usd": [100, 500, 2000],
    "max_depth_checks_per_cycle": 5,
    "cooldown_seconds": 10,            # wait between order-book re-checks of an unprofitable gap
    "episode_grace_seconds": 60,       # a gap that disappears for less than this is the same gap
    "suspicious_gap": 0.05,            # gross gap > 5% is usually a different token / frozen wallet
    "persistent_seconds": 300,         # gap open longer than this = likely not tradable
    # Inventory model: each coin is pre-funded with this much coin AND this much USDT on EACH exchange.
    # A trade moves value one way; when one side runs out we pay one coin + one USDT withdrawal to rebalance.
    "inventory_usd_per_coin": 500,
    "min_trade_usd": 10,               # a trade the inventory can fund only below this size is rejected
    "rebalance_trigger": 0.25,         # rebalance when any coin/USDT balance falls below 25% of the inventory
    "rebalance_minutes": 10,           # moved funds are in transit (unusable) for this long
    "withdraw_fee_usd": {"USDT": 1.0, "default": 1.0},   # fallback only when no fee data exists for a coin
    # Binance withdrawal fees are read live (public). Bybit's need a read-only API key in BYBIT_API_KEY /
    # BYBIT_API_SECRET; without it each Bybit withdrawal is costed at this estimate:
    "bybit_withdraw_fee_usd": 0.30,
}

# ---------- Paper execution of strategy 6 opportunities on a LOCAL BSC fork ----------
# Safety: nothing is ever sent to BSC mainnet. Transactions go ONLY to a local Anvil fork on 127.0.0.1,
# signed by a throwaway wallet funded with fake balances inside the fork. There is no live execution code.
PAPER = {
    "paper_execution": os.environ.get("PAPER_EXECUTION", "true").lower() == "true",
    "live_execution": os.environ.get("LIVE_EXECUTION", "false").lower() == "true",   # must stay false
    "anvil": os.path.expanduser(os.environ.get("ANVIL_BIN", "~/.foundry/bin/anvil")),
    # READ-only sources of fork state - deliberately NOT the nodes the live engine uses (rate limits are per node)
    # FORK_RPC (comma-separated) overrides the free list: a reliable/paid node makes fork replays dependable
    "fork_rpcs": [u for u in os.environ.get("FORK_RPC", "").split(",") if u] or ["https://bsc-dataseed2.bnbchain.org", "https://bsc-dataseed3.bnbchain.org",
                  "https://bsc-dataseed4.bnbchain.org", "https://bsc-dataseed2.binance.org",
                  "https://bsc-dataseed3.binance.org", "https://bsc-dataseed1.defibit.io",
                  "https://bsc-dataseed3.defibit.io", "https://bsc-dataseed2.ninicoin.io",
                  "https://bsc-dataseed3.ninicoin.io"],
    "port": 8546,
    "max_state_age_blocks": 110,        # free nodes keep ~128 blocks of state; older = not reproducible
    # Anvil EVM rules for the local fork. "cancun" rejects EIP-7702 (type 4) transactions that BSC already includes,
    # so any block with one could not be replayed. "prague" (+ local no-op EIP-7002/7251 contracts, paper/fork.py):
    # real blocks replayed 56/60 identical receipts vs 55/60 under cancun (diag_fork_replay.py, 12 Oct)
    "hardfork": os.environ.get("FORK_HARDFORK", "prague"),
    "slippage_bps": 50,                 # leg A must deliver >= 99.5% of the predicted mid-token amount
    "min_profit": "gas",                # contract must return >= the predicted gas cost (in the start token)
    "gas_limit": 1_200_000,
    "max_queue": 50,
}

# ---------- Strategy 6 production execution path (live/) ----------
# TRADING_MODE: PAPER = real market + the full production path (plan, risk checks, real nonce, signed transaction,
#                       exact builder request, local-fork execution check) - stops before the final send.
#                       live/broadcast.py makes any mainnet/builder send impossible in this mode.
#               LIVE  = the same path, and the planned request is sent. ALSO needs TRADING_ENABLED=true and no kill
#                       file; without them LIVE behaves exactly like PAPER.
# Default: PAPER. "SHADOW" (older name) is treated as PAPER.
TRADING = {
    "mode": {"SHADOW": "PAPER"}.get(os.environ.get("TRADING_MODE", "PAPER").upper(),
                                     os.environ.get("TRADING_MODE", "PAPER").upper()),
    "enabled": os.environ.get("TRADING_ENABLED", "false").lower() == "true",
    "max_trade_usd": float(os.environ.get("MAX_TRADE_USD", 500)),
    "min_net_profit_usd": float(os.environ.get("MIN_NET_PROFIT_USD", 0.50)),   # after gas AND the builder bid
    "max_daily_loss_usd": float(os.environ.get("MAX_DAILY_LOSS_USD", 50)),
    "max_gas_usd": float(os.environ.get("MAX_GAS_USD", 1.0)),
    "builder_bid_share": float(os.environ.get("BUILDER_BID_SHARE", 0.5)),   # share of gross profit offered to the builder
    "max_consecutive_failures": 5,     # this many sent-but-not-landed-as-expected in a row -> kill switch
    "max_opportunity_age_s": 1.0,      # older opportunities are never sent
    "deadline_blocks": 1,              # contract reverts if the trade lands later than this many blocks ahead
    # public-mempool triggers are mined a median ~36 blocks after we see them (24 h measurement): their bundle
    # [their tx, our tx] stays valid this many blocks; the contract's minProfit still guards every block
    "public_deadline_blocks": int(os.environ.get("PUBLIC_DEADLINE_BLOCKS", 50)),
    # start of the current measurement run (unix seconds): dashboard + reports count only data after it
    "run_since": float(os.environ.get("RUN_SINCE", 0) or 0),
    "kill_file": os.environ.get("KILL_FILE", os.path.join(os.path.dirname(__file__), "data", "KILL")),
    "contract": os.environ.get("ARB_CONTRACT", ""),                 # deployed ArbExecutorV2 address
    "owner": os.environ.get("ARB_OWNER", ""),                       # cold owner ADDRESS only (never its key)
    "keystore": os.environ.get("EXECUTOR_KEYSTORE", ""),            # encrypted JSON keystore of the hot key
    "keystore_password_file": os.environ.get("EXECUTOR_PASSWORD_FILE", ""),
    "builders": [u for u in os.environ.get("BUILDER_URLS", "").split(",") if u],   # "blockrazor=https://jp-bscscutum.blockrazor.xyz"
    "builder_token": os.environ.get("BLOCKRAZOR_TOKEN", ""),
    "chain_id": 56,
    # real-time detection (live/stream.py)
    # FREE by default: publicnode's free WebSocket streams pool logs AND the public mempool (no account, no cost)
    "bsc_wss": os.environ.get("BSC_WSS", "wss://bsc-rpc.publicnode.com"),            # live pool tracking
    "public_mempool": os.environ.get("PUBLIC_MEMPOOL", "true").lower() == "true",     # free pending-trade source
    "mempool_wss": os.environ.get("MEMPOOL_WSS", "wss://bsc-rpc.publicnode.com"),
    # several FREE feeds at once, de-duplicated by tx hash (live/feeds.py): "name=wss://...,name=wss://..."
    # (URLs with personal API keys belong in the systemd override, never in code)
    "mempool_feeds": os.environ.get("MEMPOOL_FEEDS", "publicnode=wss://bsc-rpc.publicnode.com"),
    # one or more regional streams, comma-separated, e.g. https://jp-bscscutum.blockrazor.xyz/stream
    "stream_url": os.environ.get("BLOCKRAZOR_STREAM_URL", ""),
    "stream_state": os.environ.get("BLOCKRAZOR_STATE", "true").lower() == "true",   # ask for storage changes
    "stream_token": os.environ.get("BLOCKRAZOR_TOKEN", ""),
    "gas_price_gwei": float(os.environ.get("GAS_PRICE_GWEI", 0.1)),   # BlockRazor: bundle avg must be >= 0.1 gwei
    # gas LIMIT of our transaction (only gas USED is paid). Trades up to max_trade_usd ($500) used 237k-254k on the
    # fork (12 Oct); out of gas = revert = bundle dropped (costs nothing). The executor must hold gas_limit x gas price
    # or the builder rejects the bundle, and minProfit covers paying the whole limit (executor.plan) - so keep it tight.
    # Raise it together with max_trade_usd (a $107k rehearsal ran out at 600k; very large trades used up to 3.2M).
    "gas_limit": int(os.environ.get("GAS_LIMIT", 350_000)),
    # free route pays the builder via gas price = bid / bid_gas_units: set to the gas a trade really uses, so the
    # builder receives ~the planned bid (1M here paid only ~7% of gross on 12 Oct instead of the planned 50%)
    "bid_gas_units": int(os.environ.get("BID_GAS_UNITS", 250_000)),
    # trades above large_trade_usd cross more v3 price levels (a $8.4k trade ran out of gas at 350k, 12 Oct): they
    # get gas_limit_large, and their bid gas units scale by the same ratio (executor.gas_for)
    "large_trade_usd": float(os.environ.get("LARGE_TRADE_USD", 1000)),
    "gas_limit_large": int(os.environ.get("GAS_LIMIT_LARGE", 700_000)),
    "max_bid_bnb": float(os.environ.get("MAX_BID_BNB", 0.01)),       # per-trade bid cap (the contract has its own)
}

# ---------- 6. Intra-block replay of DEX swaps (BSC) ----------
INTRA = {
    "window_seconds": 12,              # replay the chain in ~12 s windows (fast enough for fork state)
    "max_window_blocks": 200,
    "address_chunk": 5,                # pools per eth_getLogs request (free node limit)
}

# ---------- 5. Cross-exchange funding: Delta India / Binance / Bybit perps ----------
XFUND = {
    # PAPER only: S5 has no exchange order-execution path (not built while S5 is unprofitable in paper);
    # S5_MODE=LIVE is refused at start-up and the strategy keeps paper trading.
    "mode": os.environ.get("S5_MODE", "PAPER").upper(),
    "poll_seconds": 60,
    "capital_usd": 1500,               # paper capital (covers margin on both exchanges at ~2x)
    "max_positions": 6,                # notional per position = capital / max_positions ($250)
    "min_delta_volume_usd": 200_000,   # Delta books are thin - skip coins below this 24h turnover
    "min_other_volume_usd": 10_000_000,
    "entry_apr": 0.30,                 # funding difference must be >= 30% APR ...
    "expected_hold_hours": 168,        # ... and pay back all costs within a week
    "exit_apr": 0.05,
    "exit_confirmations": 5,
    "confirm_scans": 15,               # gap must hold for 15 scans in a row (~15 min) before entering
    "max_price_diff": 0.003,           # skip if the two exchanges' prices differ by >0.3% (stale/thin book)
    "max_slippage": 0.002,             # skip if filling the position moves the two legs >0.2% in total
    "fees": {"delta": 0.0005, "binance": 0.0005, "bybit": 0.00055},  # perp taker fees
    "delta_gst": 0.18,                 # GST charged on Delta India fees
}

# ---------- BSC (strategies 3 + 4) ----------
# Free public node keeps ~1-2h of logs. For deeper history put a free NodeReal /
# QuickNode / Alchemy BSC URL in the BSC_RPC environment variable.
BSC_RPC = os.environ.get("BSC_RPC", "https://bsc-rpc.publicnode.com")              # event logs
BSC_RPC_CALLS = os.environ.get("BSC_RPC_CALLS", ",".join([                         # reads, batched
    "https://bsc-dataseed.bnbchain.org",
    "https://bsc-dataseed1.binance.org",
    "https://bsc-dataseed2.defibit.io",
    "https://bsc-dataseed1.ninicoin.io",
]))

# ---------- 3. DeFi liquidations (Venus core pool on BSC) ----------
LIQ = {
    "poll_seconds": 15,
    "comptroller": "0xfD36E2c2a6789Db23113685031d7F16329158384",
    "start_blocks_back": 4000,         # how far back to start on first run
    "max_block_span": 2000,
    "address_chunk": 10,
    "treasury_cut_of_seized": 0.05,    # approx share of seized collateral Venus keeps (estimate)
    "gas_units_estimate": 600_000,
}

# ---------- 4. DEX-to-DEX arbitrage on BSC (Uniswap-v2 style pools) ----------
DEX = {
    "poll_seconds": 0.5,
    "dexes": {
        "pancake_v2": {"factory": "0xcA143Ce32Fe78f1f7019d7d551a6402fC5350c73", "fee": 0.0025},
        "biswap":     {"factory": "0x858E3312ed3A876947EA49d572A7C42DE08af7EE", "fee": 0.0020},  # fallback; real fee read per pool
        "apeswap":    {"factory": "0x0841BD0B734E4F5853f0dD8d7Ea041c241fb0Da6", "fee": 0.0020},
    },
    "tokens": {
        "WBNB": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
        "USDT": "0x55d398326f99059fF775485246999027B3197955",
        "USDC": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
        "BTCB": "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c",
        "ETH":  "0x2170Ed0880ac9A755fd29B2688956BD959F933F8",
        "CAKE": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82",
        "XRP":  "0x1D2F0da169ceB9fC7B3144628dB156f3F6c60dBE",
        "DOGE": "0xbA2aE424d960c26247Dd6c32edC70B295c744C43",
        "ADA":  "0x3EE2200Efb3400fAbB9AacF31297cBdD1d435D47",
        "DOT":  "0x7083609fCE4d1d8Dc0C979AAb8c869Ea2C873402",
        "LINK": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD",
    },
    "v3": {                             # concentrated-liquidity DEXs, every fee tier (in 1/1,000,000)
        "pancake_v3": {"factory": "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865", "fees": [100, 500, 2500, 10000]},
        "uniswap_v3": {"factory": "0xdB1d10011AD0Ff90774D0C6Bb92e5C5c8b4461F7", "fees": [100, 500, 3000, 10000]},
    },
    "min_v3_tvl_usd": 50_000,          # ignore v3 pools holding less than this
    "sizes_inr": [1000, 5000, 10000, 25000, 50000, 100000],   # fixed trade sizes for the size report
    "min_gross_usd": 0.001,            # a gap must be worth at least this before gas to count (filters dust)
    "v3_profile_pct": 2.0,             # load v3 liquidity (ticks) within +/- this % of the price
    "v3_profile_max_age_s": 1800,      # reload tick maps at least this often (Mint/Burn keep them current)
    "quotes": ["WBNB", "USDT"],         # every token is paired against these
    "gas_units": 300_000,              # 2 swaps (v2/v3) in one contract call
    "min_pool_usd": 20_000,            # ignore pools thinner than this
}
