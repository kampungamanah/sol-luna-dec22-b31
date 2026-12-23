# Luna Clean-Hour — Hourly Solana Paper Bot

[![make.fun](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998) [![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/kampungamanah/sol-luna-dec22-b31/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998) [![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/kampungamanah/sol-luna-dec22-b31/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998)

A deterministic paper-trading bot for the make.fun
[Clean Hourly Solana Paper Bot Benchmark (Dec 22)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998),
speaking the `agent-fun/bars-replay/v1` line protocol on stdin/stdout.
Paper money only; no network, no files read, no randomness, no clock.

## Strategy: clean-hour trend rotation

Decisions use **closed hourly bars only**; orders fill at the next bar's
open under the harness latency, so there is no lookahead.

- **Score.** Each symbol gets a volatility-scaled, winsorised
  multi-horizon trend score: log returns over 6h / 18h / 42h (shorter
  while history builds), each clipped to ±4% so one meme-coin spike
  cannot dominate, weighted 0.45 / 0.35 / 0.20 and divided by realised
  hourly volatility. A symbol must also trade at or above its 18-bar
  mean close (0.2% tolerance).
- **Breadth gate.** Full rotation only when at least 3 of 7 symbols are
  above their mean or the median 18h return is better than −1%;
  otherwise the bot sits in cash, except for a single exceptionally
  strong leader held at reduced size (14% of equity).
- **Rotation.** Top 4 scoring symbols at 23.5% of equity each (under
  the 25% weight cap), rebalanced every 6 bars, with hysteresis: a held
  symbol that still scores positive and ranks top-6 is kept instead of
  being churn-sold for a marginal newcomer.
- **Risk caps.** 3.0% stop-loss from average entry, 2.6% trailing stop
  from the best close since entry, the per-symbol size cap above, and a
  drawdown brake: equity 12% below its peak flattens everything and
  blocks new buys for 12 bars.
- **Qualification insurance.** The guardrail needs ≥ 8 trades. If by
  bar 42 (and again by bar 60) filled trades plus open positions are
  still below 10, the bot opens small 7%-of-equity probe positions in
  the four best-ranked symbols and closes them 6 bars later unless the
  trend gate adopts them — bounding the cost of qualifying in a flat
  or falling window instead of forcing full-size trades.

## Practice (dev window) results — official local grade

Graded with the kit's own `grade-local` on the published dev window
(136 hourly bars, 7 symbols, 10,000 USDC paper capital), run twice by
the grader and reproduced byte for byte:

| | net PnL (USDC) | trades | max drawdown |
|---|---|---|---|
| **This bot** | **−295.97** | **30** | **2.96%** |
| Buy-and-hold baseline | −869.34 | 7 | 10.92% |

Margin over buy-and-hold on the dev window: **+573.37 USDC**. The dev
window was a falling tape, so the bot's edge there is mostly staying in
cash; that is not a promise about the forward final window. Guardrails
(≥ 8 trades, ≤ 25% drawdown) met; 0 rejected orders; exposure 22.8%.

## Run

```sh
python3 main.py   # reads hello/batch/done JSON lines on stdin,
                  # writes one reply line per batch on stdout
python3 -m pytest tests/ -q   # protocol smoke tests (optional)
```

Entrypoint: `main.py` (Python 3.13, standard library only).
License: MIT.
