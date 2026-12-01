# BTC Race 4H — layered bot with a drought floor

Entry for the make.fun bounty "BTC Race 4H" (btc-race-4h-20261201-1000).

[![Bounty](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Rank](https://make.fun/badge/btc-race-4h-20261201-1000/haidildariell/btc-race-4h-1201-v5/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Reward](https://make.fun/badge/btc-race-4h-20261201-1000/haidildariell/btc-race-4h-1201-v5/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

Bounty page: https://make.fun/bounty/btc-race-4h-20261201-1000

## Strategy

One long position, tracked as internal layers filled from the bot's own fill
records: a trend-gated core with a grid oscillator, a dip sleeve with a
trailing exit, a deep add-on, a tempo layer for dry stretches, and a
last-resort floor that buys fill-rate insurance only when the trailing
240-bar fill count runs below the race guardrail, exiting fast so the slot
recycles quickly.
