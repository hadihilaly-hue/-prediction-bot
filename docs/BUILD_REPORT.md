# Build report: four stacked phases

Each phase appends its report here. Numbers come from a copy of the real paper ledger
(`paper-20261209T191853Z-r3159.sqlite.gz`, sha256 `2b314033…238fa6a`, verified, 3,159
runs, last run 2026-12-09 19:18 UTC). Kalshi's public API was used read-only for the
results and price-path backfills on that copy.

## Phase 1: results for every market, and fake books

Branch `feat/results-fake-books` (from `main` at 6979f94). Measurement only.

### What was built

- **Part 1.** Tables `market_results` (ticker, event_ticker, result yes/no, recorded_at) and
  `market_result_checks` (pending / void / unavailable bookkeeping), added to the ledger
  schema. `pbot results-sync` asks Kalshi (`get_markets(status=None, tickers=…)`, 50 a call,
  at most `PBOT_RESULTS_SYNC_MAX_BATCHES` = 10 calls a run) about every ticker in
  closing_quotes, shadow_decisions, maker_shadow, paper_orders and fills whose kickoff is
  4+ hours past; newest games first, then the backlog. A ticker missing from three answers
  is marked unavailable; a voided one is marked void. Results the bot already settled are
  copied from `settlements`. Runs in `paper.yml` before `pbot report`, `|| echo warning`.
- **Part 2.** `books_report.py`, `pbot books-report [--json]`, and one "Fake books" section
  in the dashboard's Details: kickoff cash-out (= round trip) by clv-report cohort and sharp
  gap with hold-to-the-end beside it; kickoff entry by 10c band and by sharp close minus
  Kalshi mid under power / Shin / proportional devig; calibration (Kalshi T-5 mid and the
  sharp close per method, by band and Brier). Stats, verdicts and fees reuse clv_report.py
  and fees.py.
- **Part 3** (second commit). `price_paths` / `price_path_fetches` tables and
  `pbot paths-sync` (`PBOT_PRICE_PATHS_MAX_CALLS` = 40, paged under Kalshi's 5,000-candle
  limit), the archive moving old path rows, and the in-game replay, in-game calibration
  and resting-exit books.
- `tests/betting_proof.py` + `tests/test_betting_proof.py`: the no-betting-change proof used
  by every later phase (fixed inputs through the strict v3 taker path, the sharp lane and
  the underdog lane; the golden file was produced by running the harness on main's code).
- `docs/CHANGES_results_books.md`.

### Gate

| Item | Result |
|---|---|
| `ruff check src tests` | pass |
| `ruff format --check src tests` | pass (116 files) |
| `mypy` | pass (53 source files) |
| `pytest -q` | pass: 852 passed, 1 skipped (main: 831 passed, 1 skipped) |
| Brief's tests: pytest-httpx results sync; one hand-computed example per book; archive move | present and passing (`tests/test_results_books.py`, `tests/test_price_paths.py`) |
| Real-ledger run: `results-sync`, `paths-sync`, `books-report`, `dashboard` | pass, no errors (numbers below) |
| No-betting-change proof, fixture ledger | pass: byte-identical to main's golden file (`tests/test_betting_proof.py`) |
| No-betting-change proof, real ledger copy | pass: `cmp` of main's and phase 1's output, byte-identical (1 v3 taker fill, 1 underdog resting order; the sharp lane places nothing on the real ledger at the frozen clock; cash 1,279.21 → 1,263.04 on both) |
| Self-review | done; one gap fixed (results copied from settlements had no event_ticker) |

### Real-ledger numbers

- **results-sync:** 1,770 due tickers, 36 lookups (Kalshi rate-limited a few, the client's
  retry absorbed it), 1,769 results recorded + 387 copied from settlements = 2,156 markets
  with a result (921 YES). 1 void (a UFC fight), 0 unavailable. A second run found nothing
  left. At the default cap (10 lookups a run) the backlog clears in 4 runs.
- **paths-sync:** 1,973 windows (1,865 in-game, 108 pre-game), 197,113 path rows, 2,102
  candle calls over three runs; 2 calls hit Kalshi's 429 after retries and were fetched by
  the next run. At the default cap (40 calls) the backlog takes about 53 runs (about a
  day). The
  gzipped ledger grows from 30.6 MB to 34.7 MB at the peak, until the archive moves path
  rows 7 days after they were fetched.
- **books-report** runs in 4 s on the full ledger; the dashboard grows 1.87 MB → 1.92 MB
  (+52 KB, the one new section) and renders in under 7 s.
- **Kickoff cash-out (round trip),** cents per contract after both fees:
  - Paper fills: 82 rows, 79 games, −3.16 [−3.93, −2.40], losing. Hold to the end on the
    same rows: +3.53 [−5.75, +12.81], no verdict.
  - v3 near misses (net_edge): 5,489 rows, 459 games, −4.07 [−4.16, −3.99], losing. Sharp
    gap 3c+: 7 rows, 6 games, −0.44 (the brief's first pass found −0.25 on 7), too early.
    Every other gap bucket loses 2.5c to 4c.
  - Practice resting orders filled (queue model): 53 rows, 31 games, −3.53 [−4.66, −2.39],
    losing. Underdog lane resting fills: 27 rows, −1.94, too early. Sharp lane resting
    fills: 38 rows, −3.14 [−4.13, −2.15], losing.
  - No group of trades clears two fees.
- **Kickoff entry** (either side at the T-5 ask, held): 4,000 sides of 2,000 markets in 874
  games, −1.91 overall (buying both sides of every market always loses spread + fees, hence
  the narrow range). No 10c band is profitable; 20-30c (−4.46) and 40-50c (−5.30) are
  losing. Sharp close minus Kalshi mid: only 554 markets have a sharp close; no bucket is
  profitable.
- **Calibration:** Kalshi T-5 mid, 2,000 markets / 874 games, Brier 0.1937; every band's
  win rate is within about 5 points of its price (40-50c and 50-60c are the only bands
  whose range excludes zero, by about 5 points each, mirror images of each other). Sharp
  close on the 554 markets that have one: Brier 0.1814 (power), 0.1815 (Shin), 0.1818
  (proportional) against Kalshi's 0.1813 on the same markets: no better than Kalshi.
- **In-game replay:** the bot's 99 real fills (85 games): hold +4.07 [−7.19, +15.34];
  sell at entry +10c +4.96 [+0.15, +9.76], which the rule labels "profitable"; 2x +1.28,
  +20c +3.89, stop at half −0.78, all no verdict. Every tracked side at the kickoff mid
  (3,730 sides, 813 games): every rule loses 1c to 3c.
- **In-game calibration:** 53,574 marks in 813 games: every band within 1.5 points of its
  price, every range spanning zero: in-game prices look calibrated (as the brief's first
  pass found on 51 games).
- **Resting exit** (53 practice fills, 31 games): sell at the T-5 bid −3.53; rest a sell at
  +1c −1.63 (fills 64%), +2c −2.48 (42%), +3c −3.07 (23%); all losing.

### Unsure about / reading choices

- **"Practice resting order with a fill"** is read as the clv-report `maker_queue` cohort
  (v3 maker shadows filled under the queue model), since the brief says to use the same
  cohorts as clv-report. The lanes' real resting fills are in their own cohorts.
- **Fills have no stored Kalshi mid at decision time**, so their sharp gap comes from the
  sharp lane's `gap_` tag where present and is otherwise "unknown". Practice orders have no
  mid either (all "unknown").
- **Sharp close** for the entry book and calibration is read back from the sharp close
  `record_sharp_clv` already stored on every scored row (all three devig methods). Checked:
  identical to recomputing it from the odds snapshots on all 553 markets (max difference
  5e-29), and 70x faster, which keeps the dashboard quick.
- **In-game window** is kickoff to kickoff + 8 hours, cut at the last candle Kalshi returns;
  the market's settlement time is not stored. Marks after the final whistle (prices at
  99c/1c until settlement) are included in in-game calibration and the replay.
- **Resting exit** uses 5-minute windows: only windows that start at or after the fill
  count, so a trade-through in the first minutes after a fill can be missed (conservative).
- **Mid entries** in the in-game replay pay the taker fee at the mid.
- **The "+10c" in-game rule on real fills** is labelled profitable by the rule (85 games,
  range just above zero), but it is the best of five rules tried on the same 99 fills;
  treat it as a lead to watch, not a finding.
- The **path books on the dashboard** cover only path rows still in the hot ledger (about
  the last 7 days of fetched games) once the archive starts moving them;
  `pbot ledger-archive-fetch` gives the full history.
- Part 3 needed `api.elections.kalshi.com` from this build environment (allowed for this
  session); in Actions the bot already reaches it.
