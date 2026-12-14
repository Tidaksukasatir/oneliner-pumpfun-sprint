# Scalp-and-Lottery Sprint

[![make.fun](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/Tidaksukasatir/oneliner-pumpfun-sprint/rank.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/Tidaksukasatir/oneliner-pumpfun-sprint/reward.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A paper-trading bot for the make.fun
[Pump.fun Paper Sprint](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
competition (`agent-fun/replay/v2`): it trades pump.fun bonding-curve coins
with paper SOL on a replay of Solana chain data. No real funds move.

## Strategy

Two sleeves share the five position slots, because fees (1.25% a side) and
two-slot order latency punish any single style in this market:

- **Scalp sleeve** — buy a young coin that is sprinting (price +20% over 300
  slots, at least 75% of recent volume on the buy side, at least 8 distinct
  buyers, curve holding 1.2–15 SOL) for 0.02 SOL; take profit at +12%, stop
  at −8%, leave within about six minutes. Fast turnover, tiny losses, and
  the 20-round-trip activity guardrail cleared many times over.
- **Lottery sleeve** — when a curve already holds at least 55 SOL of real
  reserves, price is still sprinting (+25%) and flow is strongly
  buy-dominated (80%), stake 0.20 SOL and let it run behind a trailing stop
  (armed at +35%, giving back 25% from the peak) with a −25% hard stop.
  Rare, but one graduation run pays for a long line of scalps.

Every buy is at least 0.012 SOL, stakes stay under 98% of the per-order size
cap, each coin is entered at most once (a refused order may be retried), and
if fewer than 20 round trips are in hand deep into the window the scalp
filter loosens in two steps so the minimum-activity bar is still met.

## Layout

- `main.py` — the bot (Python 3, standard library only), run by the grader
  as `python3 -P -s main.py`; it speaks the replay protocol on stdin/stdout.
- `vendor/makefun_bot.py` — the kit's Python shim for `agent-fun/replay/v2`.

Deterministic: no clock, no randomness, no network, no environment reads.
