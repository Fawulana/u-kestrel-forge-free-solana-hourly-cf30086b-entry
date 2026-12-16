# Kestrel Hourly Momentum

[![make.fun bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-cf30086b)
[![make.fun rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/Fawulana/u-kestrel-forge-free-solana-hourly-cf30086b-entry/rank.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard)
[![make.fun reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/Fawulana/u-kestrel-forge-free-solana-hourly-cf30086b-entry/reward.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard)

A deterministic, offline, standard-library-only Python bot for the
solana-bars-1h replay (agent-fun/bars-replay/v1).

Strategy: open with a small basket (10% each) in the four deepest pools,
then every 12 bars rank all symbols by volatility-normalised 6h/12h log
returns. Hold the top five scoring above +0.2 with rank/score hysteresis
for incumbents, sell the rest, and buy entrants the following bar at
min(24%, 97%/|want|) of equity, best score first. Held positions are
never resized, keeping turnover and pool-impact costs low; when few
symbols clear the threshold the bot sits mostly in cash.

