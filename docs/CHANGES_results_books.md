# Results for every market, and fake books

Measurement only. Nothing in this change places, sells or cancels an order, moves cash,
or changes a threshold, fee, stake or the entry window. A test (`tests/test_betting_proof.py`)
checks that fixed betting inputs still produce byte-identical paper orders, fills and cash
to the code before this change.

## Part 1: a final result for every market we looked at

Until now the bot only stored a game's result for markets it bought (`settlements`).
`pbot results-sync` now records the final yes/no of every market that shows up anywhere in
the ledger: closing quotes, near misses, practice resting orders, paper orders and fills.

- It waits until a game's kickoff is 4 hours past, then asks Kalshi in batches of 50, the
  same lookup the bot uses to settle its own bets.
- At most `PBOT_RESULTS_SYNC_MAX_BATCHES` lookups a run (default 10, so 500 markets).
  Newest games go first; the old backlog is worked through a little every run.
- A market Kalshi has not settled yet is asked about again later. One that Kalshi voided is
  marked `void`; one Kalshi stops serving (missing from three answers) is marked
  `unavailable`. Neither is asked about again.
- Results are in table `market_results`; the bookkeeping is in `market_result_checks`.
- Runs every cycle in `paper.yml` just before `pbot report`. If it fails, the run carries on.

## Part 2: fake books from data already in the ledger

`pbot books-report` (and the "Fake books" section at the bottom of the dashboard's Details)
answers "what if we had traded differently?". Every number is cents per contract, after
Kalshi fees, with the number of rows, the number of games and a 95% range that treats rows
from one game as one piece of evidence. A book is only called **profitable** with 30 or more
games and the whole range above zero, and **losing** with the whole range below zero.
Otherwise it says "too early" (under 30 games) or "no verdict" (range crosses zero).

1. **Kickoff cash-out (also the round-trip book).** Take every bet the bot made, every
   practice resting order that filled, and every near miss with a clean closing price, and
   sell it at the bid 5 minutes before kickoff. Result = the move to that bid, minus the
   entry fee, minus the fee to sell. Shown by the same groups as `pbot clv-report` and by how
   far the sharp books' fair price was above Kalshi's mid when we looked (below 0, 0-1c, 1-2c,
   2-3c, 3c and up). Where the game's result is known, "hold to the end" is shown next to it
   on the same rows. This is the test of whether buying early and selling at kickoff can ever
   pay two fees.
2. **Kickoff entry.** Buy either side of every market at the ask 5 minutes before kickoff and
   hold it. Shown by 10c price band and, where the sharp close is known, by how far the sharp
   close was above Kalshi's mid (power, Shin and proportional devig). Note: "all sides" buys
   both sides of every game, which always loses the spread plus fees, so its range is very
   narrow; the bands and sharp-gap rows are the useful lines.
3. **Calibration.** Do 15c sides win 15% of the time? Kalshi's mid 5 minutes before kickoff,
   and the sharp close under each devig method, against how often the side actually won, by
   10c band (both sides of each market), plus a Brier score (lower is better; the YES side of
   each market only, since the NO side repeats it).

## Part 3: price paths (in-game and before kickoff)

`pbot paths-sync` runs after results-sync. Once a game has its result, it fetches Kalshi's
1-minute prices for markets with a fill, a practice-order fill or a near miss: from kickoff
to the end of the game for all of them, and from our fill to kickoff for fills and practice
fills. It keeps a compact path, not the raw minutes: one row per 5 minutes (bid, ask, and
the highest and lowest trade in those 5 minutes), plus the best bid and the best ask with
their times. At most `PBOT_PRICE_PATHS_MAX_CALLS` calls a run (default 40; Kalshi allows
5,000 minutes per call, so long windows take two or three). Nothing is fetched twice. The
daily archive moves path rows older than 7 days out of the hot ledger, like other
snapshots, so the dashboard's path books cover roughly the last week of fetched games;
`pbot ledger-archive-fetch` rebuilds the full history for a longer look.

4. **In-game replay.** For the bot's real bets, and for both sides of every tracked market
   bought at the kickoff mid (paying the taker fee), compare holding to the end with selling
   at the first 5-minute mark where the bid reaches 2x the entry, entry +10c, entry +20c, or
   (a stop) falls to half the entry. Sales pay the taker fee. By 10c entry band.
5. **In-game calibration.** Every 5-minute in-game mid against the final result, by 10c band.
6. **Resting exit.** For each practice resting order that filled, park a sell at entry +1c,
   +2c and +3c from the fill until the kickoff buffer. It only counts as sold if a later
   5-minute window traded strictly through it (the same honest rule as the buy side, at
   5-minute resolution; windows that started before the fill do not count). Otherwise it is
   sold at the bid 5 minutes before kickoff. A resting sale pays the maker fee. Fill rate
   shown.

## How many games before a book means anything

The verdict rule needs at least **30 games** for every book. That is a floor, not a promise:
how narrow the range gets depends on how noisy the book is. Rough guide from the ledger of
2026-12-09 (estimates, they will move):

| Book | Typical spread per game | Games for a range of about ±1c | ±5c |
|---|---|---|---|
| Kickoff cash-out (sell at the bid) | about 3-4c | about 50 | 30 (the floor) |
| Hold to the end, kickoff entry, in-game replay | about 40-45c | several thousand | about 300 |
| Calibration by band | win/lose, about 45-50c | several thousand per band | about 350 per band |
| Resting exit | about 3-5c (sells near kickoff) | about 50-100 | 30 |

So the cash-out and resting-exit books can say something within weeks; anything graded by
the final result (holding, kickoff entry, in-game selling, calibration) needs hundreds of
games per row before a few cents of edge can be told apart from luck.

## Commands and settings

- `pbot results-sync [--max-batches N]`, setting `PBOT_RESULTS_SYNC_MAX_BATCHES` (10)
- `pbot paths-sync [--max-calls N]`, setting `PBOT_PRICE_PATHS_MAX_CALLS` (40)
- `pbot books-report [--json]`
