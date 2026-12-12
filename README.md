# Sharpest — Pump.fun 6h Paper Sprint

![make.fun bounty](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)
![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/yylunpdo/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/rank.svg)
![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/yylunpdo/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/reward.svg)

An entry for the make.fun bounty [Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3) (2 USDC pot).

A selective explosive-flow paper-trading bot for the pump.fun replay harness
(`agent-fun/replay/v2`): one `hello`, then a `batch` per slot, answered with
`orders` for that slot. Pure Python 3 standard library in a single
`main.py`, fully deterministic — no clock, no randomness, no network.

## Strategy

Round-trip fees (about 1.25% a side plus the tx fee) make frequent trading
bleed, so the bot trades rarely and sizes by conviction:

- **Tier A** — a young coin (under ~30 minutes) whose price has at least
  2.5x-ed inside a 600-slot window on at least 5 SOL of net buying from at
  least 12 distinct buyers, with real reserves of 5–30 SOL. Sized at the
  1%-of-reserve order cap, up to 0.35 SOL. One entry per coin, ever.
- **Tier B** — guardrail filler: if the pace of distinct coins traded falls
  behind what the 20-coin round-trip guardrail needs over a 6-hour window,
  moderate setups are taken at 0.015 SOL (after a grace period so Tier A
  gets first claim on the five position slots); late in the window the bar
  drops further so the guardrail is met even in a quiet market.
- **Exits** — −10% stop, 25% trailing stop once up 25%, a time stop for
  positions that have not worked within 600 slots, and a hard maximum hold.
  Winners otherwise run to curve completion or the end flatten.
- **Pyramid** — a position up at least 100% with real reserves of at least
  35 SOL (approaching graduation, where the order cap is large) gets one
  add of up to 0.35 SOL. Capital concentrates only in proven runners.

Parameters were tuned on the kit's published dev window, split into four
6-hour quarters to mimic the final window: the selective tier was roughly
breakeven-to-positive per quarter with drawdown under 14%, where frequent
momentum or lottery-style trading lost steadily to fees.

## Run

The grader runs it as `python3 -P -s main.py`, speaking newline-delimited
JSON on stdin/stdout. Locally:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py < messages.ndjson
```
