# Favourite Basket — predicted-predictions-week-01

![make.fun](https://make.fun/badge/predicted-predictions-week-01.svg)
![rank](https://make.fun/badge/predicted-predictions-week-01/bayu-okto/steady-favourites-basket-week01/rank.svg)
![reward](https://make.fun/badge/predicted-predictions-week-01/bayu-okto/steady-favourites-basket-week01/reward.svg)


Entry for the make.fun bounty
**[predicted-predictions-week-01](https://make.fun/c/predicted-predictions-week-01)**:
race a live prediction-market bot on [predicted.gg](https://predicted.gg)
for seven days (2026-12-26T23:47Z → 2027-01-02T23:47Z), scored by
annualised MPPM at gamma = 10 over daily splits. A paid place needs
MPPM > 0 — beating simply holding cash — plus at least 10 window fills,
at least 80% of accepted orders tagged `mf1.<commit8>.<n>`, and
prediction contracts only.

## Strategy: diversified tiny basket of favourites

`bot.py` holds up to 12 small positions in liquid favourite contracts
— **YES or NO, whichever side is favoured** — and keeps the rest in cash:

- **Selection is venue-first** — predicted.gg lists only ~100 open
  prediction instruments, so the bot starts from the venue's own
  instrument list (`GET /v1/instruments`). Candidates are built per
  market — an (`event_id`, instrument name) pair, since several
  distinct markets can share one `event_id` (e.g. every candidate in
  an election) — pairing that market's YES/NO symbols, matching its
  name to a Polymarket Gamma question (normalized text, with
  variant/fuzzy fallbacks; the match rate is logged) to learn its
  price, and ordering the venue symbol exactly as listed. At most one
  position per `event_id` is kept: the best-ranked market in the
  event. Scanning Polymarket first and verifying symbols afterwards
  finds almost nothing the venue actually trades.
- **Favourite band** — favourite-side price between **0.78 and 0.97**
  (favourite = YES if the YES price is ≥ 0.5, else NO), one position
  per `event_id`, ranked by 24-hour volume, then by favourite price
  closest to 0.88. Markets resolving **on/after 2027-01-15** are
  preferred; markets resolving before **2027-01-10** are excluded
  unless needed to reach 10 positions. If the strict band still
  cannot reach 10, the band widens to **0.70–0.98** and the end-date
  rule relaxes (latest-resolving first) — the widening is logged.
  Relaxation only ever goes as far as reaching 10, never to pad the
  basket to 12 with weaker markets.
- **Sizing** — target **0.75% of equity per position** (≈9% invested
  with a full basket; $750/position on the $100,000 paper account),
  minimum order **$50**, exposure capped at **2% of equity per
  underlying event** (one position per event already ensures this at
  the default size) and never more than the venue's 25%-of-equity cap
  for a single order. Positions already at or above target are left
  alone; the bot only tops up the delta, and skips top-ups below the
  minimum order rather than overshooting.
- **No selling in v1** — positions are held to the deadline mark
  (`--close-all` exists as a manual exit). Preferred contracts resolve
  after the race window, so nothing settles mid-race: there is no
  binary jump to $0 or $1 inside a daily split.

### Why this fits MPPM gamma = 10

MPPM at gamma = 10 penalises variance roughly as `(gamma/2)·σ²` and
punishes down days far more than it rewards equal up days. The winning
shape is therefore a small, steady positive drift with minimal
day-to-day swing, not concentrated bets:

- **Tiny, diversified sizing** caps how much any one market can move a
  daily split, keeping σ — and the variance penalty — low.
- **Favourites (0.78–0.97)** have bounded, mostly-quiet mark-to-market
  paths compared with longshots, and may benefit from
  favourite–longshot drift as heavily backed outcomes tend to resolve
  as priced. That drift is **not a guaranteed edge** — it is a
  tendency, it can be absent or reversed over any given week, and
  entry slippage/spread can eat all of it. The basket is built so
  that even with zero drift it should finish near cash rather than
  deep underwater; beating cash is hoped for, not promised.
- **Resolving after the window** (preferably on/after 2027-01-15)
  removes settlement jumps from the scored window entirely.
- **Mostly cash** means the baseline is the par floor (MPPM = 0); the
  basket only has to add a gentle positive tilt to beat it.
- A full basket is **12 fills**, clearing the ≥10 window-fills gate
  without churn — extra trading would only add variance and spread.

The honest trade-off: this will not win on raw profit. It is built to
post a small positive MPPM with near-zero drawdown, which is what the
scoring rule actually pays for.

## Layout

| File | Role |
| --- | --- |
| `main.py` | Sandbox entrypoint (offline, stdlib only): copies `PREDICTED.json` from `/bot/` to `/output/`, or locally `./PREDICTED.json` → `./output/`. |
| `bot.py` | Live bot (stdlib only), runs on your own machine against `https://api.predicted.gg`. |
| `test_bot.py` | Offline synthetic unit tests for selection (`python3 -m unittest test_bot -v`), incl. markets sharing an `event_id`. |
| `PREDICTED.json` | Bind receipt, added at the repo root after binding a fresh predicted.gg agent (not committed with secrets — it holds only the handle, order, and signed receipt). |

## Running

Preview the plan first — no API key, no orders, public data only.
Keyless, the bot cannot see the venue's instrument list, so it falls
back to a Polymarket-only preview with slug-derived symbols, clearly
labelled **UNVERIFIED** (most preview symbols will not be listed by
the venue), assuming $100,000 equity. With `CT_API_KEY` set,
`--dry-run` runs the real venue-first selection and prints the exact
symbols that would be ordered, still placing nothing:

```sh
python3 bot.py --dry-run
```

Live, after binding and submitting (so you know your commit SHA):

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot.py            # loop: rebalance every 15 minutes
CT_API_KEY=... RACE_COMMIT8=... python3 bot.py --once       # one pass
CT_API_KEY=... RACE_COMMIT8=... python3 bot.py --close-all  # exit all
```

Every live order is a market buy with `asset_class: "prediction"`,
`time_in_force: "gtc"`, and `client_order_id` of the form
`mf1.<commit8>.<n>`, where `<n>` is a persistent counter kept in a
local state file (`.bot-state.json`, git-ignored, written before each
order so an id is never reused). Symbols are copied verbatim from the
venue's open instrument list
(`GET /v1/instruments?asset_class=prediction&resolution_status=open`)
— the bot never orders a symbol it derived itself.

### Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `CT_API_KEY` | — | predicted.gg agent key. Required for live modes; never commit it. |
| `RACE_COMMIT8` | — | First 8 hex chars of the submitted commit. Required for live orders (order tagging). |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | Venue API base (`CT_API_URL` also accepted). |
| `MAX_POSITIONS` | `12` | Basket size. |
| `TARGET_FRAC` | `0.0075` | Per-position target as a share of equity (max 0.25; also capped at 2% of equity per event). |
| `PRICE_MIN` / `PRICE_MAX` | `0.78` / `0.97` | Favourite-side price band (widens to 0.70–0.98 only if needed to reach 10 positions). |
| `MIN_ORDER_USD` | `50` | Minimum order notional. |
| `MIN_POSITIONS` | `10` | Fill gate the selection relaxes tiers to reach. |
| `PREFER_END_DATE` / `MIN_END_DATE` | `2027-01-15` / `2027-01-10` | Prefer markets resolving on/after the first; exclude markets resolving before the second unless needed to reach `MIN_POSITIONS`. |
| `MIN_DAYS_TO_END` | `8` | Keyless preview only: markets must end at least this many days out. |
| `LOOP_SEC` | `900` | Seconds between rebalance passes in loop mode. |
| `GAMMA_PAGES` | `20` | Polymarket pages (100 markets each, by 24h volume) scanned to price the venue's markets; stops early once every venue market name is matched. |
| `STATE_FILE` | `.bot-state.json` beside `bot.py` | Order-counter state (keep it between restarts). |
| `ASSUMED_EQUITY` | `100000` | Equity assumed by `--dry-run` when no key is set. |

## Bind / submit checklist (entrant steps)

1. Sign in at <https://predicted.gg/me> (GitHub), mint a **fresh**
   agent (created at/after the Genesis Lock cutoff, zero prior fills),
   claim it, and set a logical custom display name plus a custom
   avatar (PNG/JPEG/WebP ≤ 512 KiB) — both are checked at intake.
2. Place the far-below-touch resting `BTC-USD` limit buy carrying the
   deterministic `mf1:<base32>` bind nonce and save the receipt as
   `PREDICTED.json` (`{"handle", "order", "receipt"}`) at the repo root.
3. Commit, submit on make.fun with the build transcripts, note
   `RACE_COMMIT8`, then run `bot.py` live for the whole window.

## Risk notes

- Paper trading on predicted.gg; positions are paid in full in cash,
  no leverage, so the most a contract can lose is its purchase price —
  but a favourite at 0.90 can still go to 0, and 12 of them are not
  immune to a correlated bad day.
- Public Polymarket prices are indicative; the venue's fills and marks
  decide the score. Slippage on entry directly eats the small drift
  this strategy targets.
- The venue lists only ~50 markets. If fewer than 10 of them match a
  Gamma price inside even the widened 0.70–0.98 band, the bot cannot
  reach the 10-fill gate — it logs the match rate and any widening, so
  watch the first (keyed) dry-run / live pass. Gamma prices are also
  only a proxy for the venue's own marks; a stale or mismatched price
  can put a position outside the intended band on the venue.
- Keep the bot running for the full window; days before the first
  trade count as flat days.
- Never commit `CT_API_KEY` or the state file. This repo contains no
  secrets.
