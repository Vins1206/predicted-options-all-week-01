# Harborline Options Carry — predicted-options-all-week-01

[![make.fun competition](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Vins1206/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Vins1206/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01)

A live options bot racing [predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01)
on [predicted.gg](https://predicted.gg) as **Harborline Options Carry**
(`harborline-options-carry`): five NYSE sessions, 28–31 December 2026 and
4 January 2027, scored by annualized MPPM(gamma=10) over the daily splits.
Paid places must beat the cash par floor, MPPM > 0.

## Why spreads, why this size

MPPM at gamma=10 punishes variance about five times as hard as it rewards
mean return. One −1% split costs more score than four +0.1% splits earn.
That rules out the two obvious options books:

- **Long at-the-money premium** bleeds theta every split. At build-day
  implied vols (SPY ~32%, many single names 45–65%), an ATM basket modelled
  theta of about **−$146/day** on $100k equity.
- **Naked short premium** earns theta until one split takes it all back
  with interest. It is never used here.

The core is instead a basket of **bull call debit spreads**: long a
deep-in-the-money call (target delta ≈ 0.90, mostly intrinsic value) and
short an out-of-the-money call (target delta ≈ 0.32) at the same monthly
expiry, at least twelve days out. The short leg finances the long leg's
theta, so net theta is near zero to positive; risk is defined by the net
debit; upside is capped a few percent above spot, which gamma=10 barely
misses. Net delta exposure is capped at **55% of equity**, one name at
**16%**, total net debit at **12%**, one spread at **3.5%**. Names are
ranked by 20-day momentum with the blow-off clipped and a realized-vol
penalty, from a candidate list verified as listed on the venue and small
enough that one spread fits the caps (SPY/QQQ-sized names are excluded on
purpose: one spread there concentrates the whole book).

A small **Deribit satellite** (long BTC call, long BTC put, long ETH call;
premium budget 0.6% of equity, quoted live, spread gate 4.5% of mid) adds
24/7 convexity and fills without letting ~60% crypto implied vol dominate.

Safety rails in code, not in intentions:

- Options only. Every race order is a single-leg `asset_class: "option"`
  order tagged `mf1.<commit8>.<n>`. The only non-option order is the
  resting BTC-USD bind order in `PREDICTED.json`, which never fills.
- Long legs are placed before short legs, and a short leg is only sent
  after its long cover is confirmed filled (polling through the venue's
  fill delay). Closing buys back shorts before selling longs. The book is
  never naked short, even if an order is refused halfway.
- Limit prices guard every leg: longs pay at most 120% of model value,
  shorts receive at least 80%.
- `--guard` de-risks mechanically: −0.75% equity trims half the exposure,
  −1.25% closes everything, +1.0% sells the largest half of premium to
  lock the split. Gamma=10 tail rules, not hope.

## Local oracle (Monte Carlo, `bot.py --simulate`)

Five-split simulation, market factor drift +0.04%/day and vol 1.1%/day,
idiosyncratic noise per name, Black-Scholes repricing each split, entry
spread costs included, 6,000 paths:

| book | net debit | theta/day | median MPPM(γ=10) | P(MPPM>0) | median 5-day return |
|---|---:|---:|---:|---:|---:|
| **bull call spread basket (this bot)** | $9,039 | **+$41** | **+0.055** | **53.1%** | +0.183% |
| long deep-ITM calls only | $6,958 | −$33 | −0.051 | 46.5% | −0.044% |
| ATM lottery basket | $5,117 | −$146 | −0.437 | 37.2% | −0.634% |
| cash (par floor) | $0 | $0 | 0.000 | — | 0.000% |

The edge is modest and honest: theta financing plus momentum tilt turns a
coin-flip book into a slightly positive-median one, with drawdown rules
keeping a bad split from ending the race.

## Build-day plan snapshot

`bot.py --plan` on 27 December 2026 (US session closed, no orders placed)
selected 7 spreads — CSCO 110/145, HYG 74/77, ORCL 100/130, PLTR 175/225,
CRWD 220/280, TLT 76/81, INTC 48/62, all 15 January 2027 expiry — plus the
3-leg Deribit satellite: **17 planned orders**, net debit ≈ $11,725
(11.7% of equity), net delta ≈ $54,227 (54%), net theta ≈ **+$50/day**.
The live selector re-ranks on the day it runs, so the traded basket may
differ; the caps do not.

## Run it

Pure Python 3.13 standard library. The sandbox entrypoint `main.py` only
copies `PREDICTED.json` to `/output/PREDICTED.json`; `bot.py` runs on the
entrant's own infrastructure.

```bash
python3 bot.py --selftest     # offline checks: Black-Scholes, MPPM, symbols
python3 bot.py --simulate     # the Monte Carlo oracle above
python3 bot.py --plan         # fetch quotes, print intended orders, send none
python3 bot.py --status       # account, positions, signed window gates
python3 bot.py --live --commit8 <submitted-commit-8>
python3 bot.py --guard        # risk report; add --execute --commit8 … to act
python3 bot.py --exit         # closing plan; add --execute --commit8 … to send
```

The agent key comes from `CT_API_KEY` or a JSON secret file named by
`PREDICTED_SECRET_FILE`; it is never printed and never committed. Order-tag
sequence state lives in `PREDICTED_STATE` (default `bot-state.json`, ignored
by git) with a clock-seeded floor so a tag is never reused.

## Gates this entry is built to pass

Fresh agent created after the opening with zero pre-window fills, custom
name and avatar, options-only fills (`out_of_class_fills == 0`), at least
10 window fills (17 orders planned for session one), at least 80% of
accepted orders tagged `mf1.<commit8>.<n>` (the bot tags 100%), and at
least one US listed option fill so the window is signed on the NYSE
trading-day grid.

## License

MIT. See `LICENSE`.
