# Muara Perp Trend

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01) [![rank](https://make.fun/badge/predicted-perps-week-01/Buruhcrypto777/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01) [![reward](https://make.fun/badge/predicted-perps-week-01/Buruhcrypto777/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

Entry for the make.fun **predicted-perps-week-01** race: a live paper-trading
bot for crypto perpetuals on [predicted.gg](https://predicted.gg), running
under the display name **Muara Perp Trend**.

## The idea

The race is scored with MPPM at gamma = 10 over daily equity splits. That
measure rewards a steady climb and punishes a deep down day far more than it
rewards an equally large up day; a single liquidation floors the score, and
only a score above cash par (zero) can take a prize. So this bot trades like
it has something to lose:

- **Trend, both ways.** For the listed USD perpetuals (BTC, ETH, SOL,
  HYPE, NEAR, XRP and ZEC)
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"` — never spot), a
  12-vs-36-bar EMA gap on 15-minute closes must agree with a 12-bar
  rate-of-change before the bot goes long or short. Disagreement means flat.
- **Small by construction.** Total open notional is capped at 40% of equity
  and any one symbol at 15%, so effective leverage stays under 0.5x — far
  from liquidation territory. Position size also shrinks when realised
  volatility runs hot and grows a little with trend strength.
- **Tranched entries.** A position is built in quarters, one tranche per
  five-minute tick, so one bad print never carries the full size and every
  order sits far below the 25%-of-equity single-order limit.
- **Defined exits.** A position 3.5% under water is closed (with a two-hour
  cooldown before that symbol can re-enter), a trailing exit arms after a
  +2.5% favourable move and fires on a 1.8% give-back, half the position is
  banked at +6%, and a confirmed trend flip closes the trade.
- **Funding-aware.** Entries are skipped when hourly funding would charge
  the intended side more than 0.05% per hour.

Prices and funding come from Hyperliquid's public info endpoint (the venue
these contracts mirror), since predicted.gg serves no market data; if candle
data is unavailable the bot falls back to price snapshots in its state file.

## Layout

- `main.py` — the sandbox entrypoint. It copies `PREDICTED.json` (the signed
  bind receipt, committed at the repo root) to the output directory,
  byte for byte. Nothing else is scored from the sandbox.
- `python/bot.py` — the live strategy described above. Pure Python 3.13
  standard library, no third-party packages anywhere in this repo.
- `PREDICTED.json` — bind receipt tying the predicted.gg agent to this entry.

## Running the bot

The bot runs on the entrant's own infrastructure during the race window. The
API key comes from the environment and is never committed:

```sh
export PREDICTED_API_KEY=...        # bound agent's Bearer key
export RACE_COMMIT8=abcd1234        # first 8 hex chars of the submitted commit

python3 python/bot.py --check       # print equity + open positions, exit
python3 python/bot.py --once        # one live tick, then exit
python3 python/bot.py               # loop: one tick every 5 minutes
```

Every race order is tagged `client_order_id = mf1.<commit8>.<n>` with a
monotonic counter persisted in the state file (`~/.muara-perp-trend/state.json`
by default, override with `--state`) *before* each order is sent, so restarts
never reuse an id. A refused order is logged and left alone — the bot never
resends an intent blindly.

To rehearse without touching the venue, feed it a local fixture:

```sh
python3 python/bot.py --dry-run --fixture fixture.json
```

where the fixture holds `equity`, `positions`, per-symbol close-price series
under `prices`, optional `funding` rates, and `commit8`. Dry-run prints the
orders it would place, with their would-be tags, and sends nothing.

## Risk notes

This is a paper-trading competition entry, not financial advice. The caps
above are deliberately conservative for the scoring function; they also mean
the bot will sit out choppy tapes and leave money on the table in a vertical
move. That trade is the point.
