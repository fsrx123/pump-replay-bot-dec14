# Pump Replay Bot — Selective Momentum

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/fsrx123/pump-replay-bot-dec14/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/fsrx123/pump-replay-bot-dec14/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for the make.fun pump.fun six-hour replay
competition, entered by @fusu888. It trades paper SOL only; no real funds
move.

## Strategy

Most pump.fun launches die within minutes, and buying on sight mostly buys
the creator's exit liquidity. This bot is deliberately late and picky: it
only joins a coin after other buyers have already proven demand.

**Entry — all of these must hold:**

- The coin is at least ~70 slots old (never bought on sight) and its curve
  already holds 1–25 SOL of real reserve: alive, but not yet late.
- Over the last ~45 slots there were at least 5 buys from at least 5
  distinct wallets, with at least 1 SOL of net inflow.
- Price is up 5–70% across that window and still within 8% of the window
  high — rising, but not a vertical chase or a fading spike.
- No single buyer accounts for more than 60% of the inflow, and the newer
  half of the window still brings in at least 70% as much as the older
  half, so demand is broadening rather than exhausting.
- The creator has not sold.

Surviving candidates are ranked by buyer count, net inflow, and inflow
relative to curve size, and the best are bought first.

**Sizing:** a probe of about 1.5% of starting capital (further limited by
the harness cap of 1% of the curve's real reserve, and never below
0.01 SOL), topped up once toward about 2.5% of capital only while the
position is already up at least 10% and demand still confirms. At most
five positions are open at once (the harness cap), and a coin is never
re-entered, so every trade is a distinct round trip.

**Exits:**

- Stop-loss at about −25% versus cost.
- Trailing stop that arms after +40% and sells 25% below the peak value;
  a position that triples is sold outright.
- Immediate exit if the creator sells after entry.
- Staleness exit when the coin stops trading, a maximum holding period so
  slots recycle into fresh coins, and a flatten near the end of the
  six-hour window.

**Guardrails:** the competition requires round trips of at least 0.01 SOL
on at least 20 coins and a maximum drawdown of 50%. Small probes, the
stop-loss and the position cap protect the drawdown side, and a drawdown
brake marks equity to the curves each batch: probes halve once equity is
15% under starting capital and fresh entries pause 30% under, so a bad
stretch cannot deepen toward the limit. For the count
side the bot tracks its round-trip pace against the window and
progressively loosens the entry thresholds (younger coins, fewer buyers,
smaller inflow, wider price band) if it falls behind, so it keeps trading
through the window instead of sitting in cash.

## How it runs

`main.py` is the entrypoint. It puts `vendor/` on `sys.path` and hands a
batch callback to the vendored `makefun_bot.py` shim (the kit's Python SDK,
copied unmodified), which speaks the `agent-fun/replay/v2` protocol: a
`hello` message with capital and caps, then one batch per slot with
events, marks, fills and the account, answered by one reply of orders per
batch.

The bot is fully deterministic — no clock, no randomness, no file or
network IO beyond the harness batches — so repeated executions produce
identical order logs. Candidate ranking breaks ties by mint address, and
per-coin trade history is pruned to a rolling window so memory stays
bounded over a six-hour run. It uses only the Python standard library.

Layout: `main.py` (the strategy), `vendor/makefun_bot.py` (the kit SDK
shim, unmodified), and this README.

To grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process
```

Entry for the make.fun bounty: https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750
