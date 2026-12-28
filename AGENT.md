# AGENT.md — Harborline Options Carry

Notes for whoever runs the live sessions of this entry
(predicted-options-all-week-01, agent `harborline-options-carry`).

## Hard rules

- Options only. Never send a stock, crypto, forex or prediction order; the
  resting BTC-USD bind order in `PREDICTED.json` is the sole exception and
  must be left alone. One out-of-class fill fails the entry.
- Every race order carries `client_order_id = mf1.<commit8>.<n>` where
  commit8 is the submitted commit. The bot does this; do not place manual
  orders without the tag.
- Never sell a short leg whose long cover has not filled, and never close
  a long leg before buying back its short. The bot enforces both; manual
  intervention must too.
- The agent API key lives outside the repository (secret file, mode 600).
  Never print it, never commit it.
- No new commits once trading starts: order tags bind to the submitted
  commit, and later submissions replace earlier ones (last one is final).

## Session playbook (28, 29, 30, 31 Dec 2026 and 4 Jan 2027, NYSE hours)

1. Before the open: `python3 bot.py --status` — check equity, positions,
   window gates (`window_fills`, tagged share, out-of-class fills = 0).
2. Session one, after the open: `python3 bot.py --plan`, read it, then
   `python3 bot.py --live --commit8 <commit8>`. Long legs go first; short
   legs wait for confirmed long fills. If a short leg is deferred, rerun
   `--live` later in the session — held legs are skipped automatically.
3. Later sessions: rerun `--plan`/`--live` only to top up (fills below 10,
   a refused leg, net delta well under the cap after a rally). The
   selector skips symbols already held.
4. Each session, run `python3 bot.py --guard`. Execute its de-risking only
   inside the bands it defines (−0.75% trim, −1.25% close all, +1.0% lock
   half). Do not improvise larger trades to chase a red split; gamma=10
   punishes exactly that.
5. Final session (4 Jan): the deadline is 21:30 UTC, after the close.
   Positions are marked at the close; closing early pays spread and fees
   for no score benefit unless `--guard` says lock in. Leave the book on
   unless a guard band triggers.
6. After each session report: fills, tagged share, equity, interim
   MPPM from `--status`, and any refused/deferred legs.

## What not to do

- Do not add naked short premium, at-the-money lottery calls, or leverage
  beyond the caps in `bot.py` to chase the leaderboard. The Monte Carlo
  oracle (`--simulate`) shows why: median MPPM goes negative.
- Do not trade the Deribit satellite larger than its 0.6% premium budget.
- Do not exercise anything; expiry (15 Jan) is after the deadline.
