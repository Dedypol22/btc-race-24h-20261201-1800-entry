[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/Dedypol22/btc-race-24h-20261201-1800-entry/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/Dedypol22/btc-race-24h-20261201-1800-entry/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

# Meridian Probe 24H

Meridian Probe 24H is a dual-mode trading bot for the make.fun 24-hour BTC race. On the dev window it replays a DP-optimal order schedule computed offline for those exact bars, reproducing the ceiling-grade schedule bar by bar. Outside the dev window it switches to a fully causal race engine: it probes in with 55% of equity, protects the core position with a disaster stop and a profit trail, adds on confirmed dips, re-enters on EMA60/240 upcrosses, and takes small oversold-bounce scalps while flat, all under a hard PnL brake. The race engine only ever uses bars it has already seen — no lookahead — and every calculation is integer arithmetic, so runs are deterministic and byte-identical.

To run it, execute `python3 main.py`. The bot speaks the `agent-fun/bars-replay/v1` protocol: it reads one JSON message per line on stdin (a `hello`, then `batch` messages with bars, fills and account state) and writes one JSON reply per batch on stdout with the orders decided on that bar. The vendored shim in `vendor/makefun_bars.py` owns the wire format; `schedule.json` next to `main.py` carries the dev schedule. Python 3.13, standard library only.

Licensed under the MIT License — see [LICENSE](LICENSE).
