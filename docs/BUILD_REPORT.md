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

## Phase 2: clear dashboard front page and two traders

Branch `feat/clear-dashboard-two-traders` (from phase 1's tip). Display only.

### What was built

- `traders.py`: one league mapping (`LEAGUES`, 17 series, 5 groups; unknown series under
  its ticker in Other), the trader split by entry price (Underdog under 27c, Edge 27c and
  up, unreadable price "Unassigned") of every cash fill since 2026-11-11 UTC, cards
  (fake $1,000 bankroll + settled profit, bets/open/settled, wins vs implied, settled
  profit with the settlement arithmetic, "Price moved after we bought" = mean clv_kalshi
  with the game-clustered range, the clv-report verdict rule, profit line) and league
  tables with group subtotals. Wins and losses read the final result through phase 1's
  `results_map` (market_results, falling back to settlements). `pbot traders [--json]`,
  in `paper.yml` after `pbot report` with `|| true`.
- `front_page.py` and the dashboard template: "Last run" (local time, warning style when
  more than 90 minutes old, re-checked in the browser), four big numbers, the existing
  account chart moved up, the two trader cards, open bets and the last 10 results in plain
  words (team names from teams.json, game title from event_titles, local times), "Show all"
  built in the browser from the bets already in the page data. Every existing section moved
  unchanged, in order, into one collapsed block "Details for diagnosing the bot".
- `docs/CHANGES_dashboard_front_page.md`.

### Gate

| Item | Result |
|---|---|
| `ruff check src tests` | pass |
| `ruff format --check src tests` | pass (119 files) |
| `mypy` | pass (55 source files) |
| `pytest -q` | pass: 880 passed, 1 skipped |
| Brief's tests (`tests/test_traders.py`): 26c Underdog / 27c Edge and trader totals add up to all fills since 2026-11-11; one case per league and per group, unknown series in Other, league rows add up to group subtotals; verdict wording at 29, at 30 spanning zero, at 30 fully below; render and `pbot traders` write nothing; every old heading still on the page inside the Details block | present and passing (28 tests) |
| Existing dashboard tests (`test_dashboard_measurements.py`, `test_dashboard_script.py`, `test_v5_dashboard.py`) | pass, **not modified** |
| Real-ledger run: `pbot traders`, `pbot dashboard`, phone (380px) and desktop (1280px) rendering in Chromium | pass: no script errors, no horizontal scroll at 380px, "Show all" builds all 168 results |
| No-betting-change proof | pass: fixture golden file byte-identical; real-ledger output byte-identical to phase 1 (and main) |
| Self-review | done; see the notes below |

### Real-ledger numbers

- 121 cash fills since 2026-11-11: Underdog 53 (42 old underdog lane + 11 sharp-lane
  longshot), Edge 68 (66 sharp-lane main + 2 strict v3), unassigned 0. 53 + 68 = 121.
- Settled profit: Underdog +$113.91, Edge +$69.95; sum +$183.86 = the settlements total of
  those markets ($183.86). Wins: Underdog 8 vs 7.3 implied, Edge 23 vs 19.7 implied.
- Price moved after we bought: Underdog −0.5c (range −1.6 to +0.7) over 42 graded games,
  Edge −0.4c (−1.6 to +0.7) over 34: both "Too early to tell (… range crosses zero)".
  No league or group has 30 graded games yet.
- Front page: account value $1,741.77 (up $6.91 this week), settled profit +$741.77,
  44 open bets with $462.56 at stake, record 61–107 (prices implied 52.8 wins).
- Page size: main 1,867,423 bytes (306,603 gzipped); phase 1 1,919,639 (313,482);
  phase 2 1,978,643 (322,834). Phase 2 adds 59 KB (+3.1%, +9 KB gzipped).

### Unsure about / reading choices

- **"Do not make the page heavier"** is not fully met: the front page adds 59 KB raw
  (9 KB gzipped). I cut what I could: "Show all" is built in the browser from data the page
  already carries (it was 79 KB as server-written rows). Rendering the Details tables only
  when opened was not cheap: one script renders every section, so I left it.
- **Money signs:** profit and loss always carry a sign; balances and stakes (account value,
  fake bankroll, dollars at stake) are shown as plain dollar amounts, since "+$1,741.77"
  for a balance reads like a gain.
- **Verdict at 30+ games with a range crossing zero** reads "Too early to tell (N games,
  range crosses zero)" rather than "(N of 30 games)", which would be wrong at N ≥ 30.
  League tables use the short form "Too early (7/30)".
- **Front-page record and account value** cover all fills since September; the trader
  cards cover cash fills since 2026-11-11 as the brief says. Open bets and results from
  before 2026-11-11 show "Before the traders" as their trader.
- **"Write nothing to the ledger"** is tested on content (every row of every table). Opening
  a `Ledger` already changes the SQLite file header bytes on main too; that is unchanged.
- The old "Open bets" and "Recent results" tables are kept inside the Details block
  ("nothing is removed"), so those two headings appear twice on the page.

## Phase 3: data plan (settings versions and the go-live test)

Branch `feat/data-plan` (from phase 2's tip). Recording and display only.

### What was built

- `settings_versions.py`: `betting_settings()` (every Settings field is classified as
  betting or not; a test fails on an unclassified one; secrets never included), a 10-char
  hash id, table `settings_versions` (id, first_seen, last_seen, settings_json, one-line
  diff) and `settings_current`. `pbot paper` records the version at the start of each run;
  SQLite triggers stamp `settings_version` on every new row of runs, fills, paper_orders,
  shadow_decisions and maker_shadow (nullable column; old rows read "before versions").
  The Ledger adds the column and triggers additively on open.
- `docs/SETTINGS_HISTORY.md`: the eight betting-setting changes since 2026-11-11 from git
  history, with the UTC time each reached `main`; linked from the dashboard.
- `--settings-version <id|current|all>` (default all) on `pbot clv-report` and
  `pbot traders`; both print which versions the numbers cover and how many rows/bets each
  holds; the scoreboard function takes the same filter and the front page shows the
  coverage line.
- `golive.py` and the front-page section "Is anything ready for real money?" under the two
  traders: one row per trader (all leagues) and per trader and league, five items with
  where each stands, Ready / Not yet / Not working, the headline sentence, the thresholds
  (`golive_min_games` 100, `golive_min_settled` 60, new settings) and "live trading stays
  off". It reuses phase 2's trader split, league mapping and `load_bets`.
- `docs/CHANGES_data_plan.md`.

### Gate

| Item | Result |
|---|---|
| `ruff check src tests` | pass |
| `ruff format --check src tests` | pass (122 files) |
| `mypy` | pass (57 source files) |
| `pytest -q` | pass: 890 passed, 1 skipped |
| Brief's tests (`tests/test_data_plan.py`): betting change changes the id, path / odds pacing do not; new fills, orders and shadow rows carry the id, old rows read "before versions"; diff names key and both values; go-live 99 games Not yet, 100 spanning Not yet, 100 above with 60 settled Ready, fully below Not working; rendering writes nothing and no secret is stored | present and passing (10 tests) |
| Real-ledger run: `pbot clv-report` (all / current), `pbot traders` (all / current), `pbot dashboard`, go-live table | pass, no errors |
| No-betting-change proof | pass: fixture golden byte-identical; real ledger byte-identical to phase 2, both with no version recorded and with a version recorded first (so the triggers fire); the new `settings_version` column is the only difference and is excluded by name in the harness |
| Self-review | done; see the notes below |

### Real-ledger numbers

- All 212 existing fills (121 since 2026-11-11) and every other row read "before
  versions"; `--settings-version current` gives empty reports until the first run.
- The workflow's settings (workflow defaults, without repository Variables) hash to
  `84e49e872a` (94 betting settings). The code defaults hash to `209a9d64ce`.
- Go-live: 18 rows (Underdog and Edge, all leagues plus 7 and 6 leagues), all
  **Not yet**; headline "Nothing is ready yet." Largest: Underdog all leagues 42 of 100
  games, range after fees −2.0c to +0.3c, 42 of 60 settled (8 wins vs 7.3 implied); Edge
  all leagues 34 of 100 games. Every row also fails item 2 until bets made under a
  recorded version accumulate.

### Unsure about / reading choices

- **Which settings count as betting.** I included everything that can change a pick,
  price, size, timing or cash, including the kickoff buffers, in-play guards, maker-gate
  thresholds, the bookmaker list (it defines the fair price) and `paper_starting_cash`
  (sizing uses bankroll fractions). Odds-pull pacing is out, as the brief says, even
  though which games get priced can indirectly change bets.
- **"Versions whose diffs do not touch that trader":** only the old underdog lane's own
  settings are treated as Underdog-only; everything else (including the sharp lane's
  settings) can touch both traders, because both lanes and strict v3 can buy across the
  27c line. That makes item 2 strict.
- **Stamping via SQLite triggers** keeps betting code untouched. Rows written by other
  commands (not `pbot paper`) also get the last recorded version.
- **The dashboard does not record a version** (so rendering writes nothing); the go-live
  "current version" is the last one a run recorded, or the hash of the settings the
  dashboard runs with if none was recorded yet.
- **Item 5 (cash switched off)** always passes until phase 4 adds the switch.
- **Settings history** covers workflow and code defaults only; repository Variables are
  not in git.

## Phase 4: per-league cash switch and per-trader limits — stopped, not built

Phase 4 was not built and no PR was opened for it. Its brief says: "With the defaults,
show (by replaying the current ledger) how many past entries these guards would have
blocked. If the answer is more than a handful, stop and report before merging anything,
because the owner wants the bet rate kept." The replay was run first, and the answer is
far more than a handful. For the same reason **nothing has been merged** (phases 1-3
included); the four-phase task granted merge permission only after all checks pass, and
this check says to stop before merging anything.

### Replay of the per-trader guards (brief defaults: $50 daily loss, 30% open budget)

Method: every cash entry since 2026-11-11 in time order (taker fills, and cash resting
orders when placed; no-cash orders left out), each classified by the phase 2 trader split.
An entry is blocked when its trader's settled profit that UTC day had already reached
−$50 at its worst point (`trader_daily_loss`), or when the trader's open cost (unsettled
fills plus open cash resting orders) plus the entry's cost would exceed 30% of the
bankroll (cash plus open cost from the last `runs` row before the entry,
`trader_budget`). Past entries are not removed when an earlier one is blocked, so this
is an upper bound for the budget guard.

| Daily loss / open fraction | Entries blocked (of 1,128) | Real cash bets that would not have happened (of 121) |
|---|---|---|
| **$50 / 0.30 (brief defaults)** | **372** (370 budget: 260 Edge, 110 Underdog; 2 daily loss, Underdog) | **40** (2 bought at the ask, 38 resting orders that later filled) |
| $50 / 0.45 | 25 | 6 |
| $50 / 0.60 | 2 (daily loss only) | 0 |
| $50 / 1.00 | 2 (daily loss only) | 0 |
| $100 / 0.60 | 0 | 0 |

The budget guard is what bites: the sharp lane alone may use 60% of the bankroll today
(`PBOT_SHARP_LANE_MAX_OPEN_FRACTION`, raised on 2026-12-02), and most of it is the Edge
trader, so a 30% cap per trader would cut its entries roughly in half from 2026-12-02 on.

### What the cohort switch would do on its first run

No cohort has 30 graded games, so with `PBOT_COHORT_SWITCH=auto` nothing would be switched
off on the first run (grades are clv_kalshi of placed cash fills, game-clustered 95%
range, from the real ledger):

| Trader | League group | Graded games | Grade (mean ¢) | 95% range ¢ | Verdict | Off on first run |
|---|---|---|---|---|---|---|
| Underdog | NFL | 7 | +1.07 | −2.73 to +4.87 | none | no |
| Underdog | College football | 15 | −1.17 | −2.96 to +0.62 | none | no |
| Underdog | College basketball | 0 | – | – | none | no |
| Underdog | Soccer | 20 | −0.50 | −1.99 to +0.99 | none | no |
| Underdog | Other | 0 | – | – | none | no |
| Edge | NFL | 5 | −0.70 | −3.88 to +2.48 | none | no |
| Edge | College football | 11 | +0.00 | −2.26 to +2.26 | none | no |
| Edge | College basketball | 0 | – | – | none | no |
| Edge | Soccer | 18 | −0.61 | −2.05 to +0.83 | none | no |
| Edge | Other | 0 | – | – | none | no |

### What the owner needs to decide before phase 4 can be built

1. The per-trader open budget default: 0.30 blocks a third of real bets; 0.60 (the sharp
   lane's current budget) blocks none in the replay; or leave the per-trader budget guard
   out and keep only the daily loss guard.
2. Whether to merge phases 1-3 now (they change no bets: each passed the byte-identical
   orders/fills/cash proof on the real ledger) and build phase 4 later with the chosen
   default.

The cohort switch part of phase 4 (no-cash path for the sharp lane and strict v3, the
`cohort_switch` table, `PBOT_COHORT_FORCE_CASH`) was not started either, since the
brief's stop applies to the whole phase.

## Phase 4: per-league cash switch and per-trader limits (built after the owner's decision)

Branch `feat/cohort-switch` from `main` after PRs 116-118 were merged (2026-12-10). The
owner chose a per-trader open budget of 0.60 after the stop above; everything else follows
the brief. **This phase changes betting** (paper only).

### What was built

- `cohort_switch.py`: verdicts per trader x league group from placed cash fills only
  (phase 2's `load_bets`, trader split and league groups; clv_report's clustered range and
  verdict rule), the `cohort_switch` table recording the first rejection, the switch
  (`PBOT_COHORT_SWITCH` off | auto, code default off, workflow default auto), the override
  (`PBOT_COHORT_FORCE_CASH`, documented, not set), the per-trader limits
  (`PBOT_TRADER_MAX_DAILY_LOSS` 50, `PBOT_TRADER_MAX_OPEN_FRACTION` 0.60) and a per-cycle
  `CycleGate` the engine builds at the start of each paper cycle (never in live mode).
- No-cash paths: the old lane sends a switched-off cohort's pick down its existing no-cash
  path; the sharp lane and strict v3 book the same pick at the same price under the same
  fill rule in `shadow_decisions` with reason `cohort_nocash` (resting orders become
  no-cash orders whose fill is booked there); all tagged `no_cash,cohort_nocash`, each
  with a `cohort_rejected` block; no re-entry in the same game/position; graded by
  `record_clv` like the lanes' other no-cash rows.
- Per-trader limits applied after each lane's own guards (so existing block reasons are
  unchanged), with `trader_daily_loss` / `trader_budget` blocks; one trader tripping does
  not affect the other.
- Dashboard: a Cash column on each trader card's league table ("On", "Off since <date>
  (rejected: N games, grade X)", "Forced on") and a "since switched off" line per
  switched-off cohort; the go-live "Cash" item reads the switch.
- `scripts/replay_trader_guards.py`, `docs/CHANGES_cohort_switch.md`, workflow settings.

### Gate

| Item | Result |
|---|---|
| `ruff check src tests` | pass |
| `ruff format --check src tests` | pass (124 files) |
| `mypy` | pass (58 source files) |
| `pytest -q` | pass: 905 passed, 1 skipped |
| Brief's tests (`tests/test_cohort_switch.py`): 29 games below zero not switched, 30 switched, 40 spanning not; verdicts ignore no-cash rows and looks; a rejected cohort's entry moves no cash and opens no position but is recorded and graded, while another cohort's entry in the same cycle is unchanged; `PBOT_COHORT_FORCE_CASH` restores only the named cohort; off (and auto with nothing rejected) byte-identical to the golden file; one trader tripping does not block the other | present and passing (15 tests) |
| `PBOT_COHORT_SWITCH=off`, default limits: byte-identical proof | pass on the fixture ledger (golden) and the real ledger (`cmp` against phase 3) |
| `auto` on the real ledger | pass: also byte-identical; no cohort recorded; dashboard shows "On" for all 18 league rows |
| Replay of the per-trader limits at the defaults | 2 of 1,128 entries blocked (2 Underdog resting orders on 2026-11-28, daily loss); 0 of 121 real bets |
| Self-review | done; one bug found and fixed (below) |

### Real-ledger numbers

Every cohort's verdict on the current ledger (placed cash fills since 2026-11-11, graded
by clv_kalshi): Underdog NFL 7 games (+1.07c, −2.73 to +4.87), College football 15 (−1.17,
−2.96 to +0.62), Soccer 20 (−0.50, −1.99 to +0.99), College basketball and Other 0; Edge
NFL 5 (−0.70, −3.88 to +2.48), College football 11 (+0.00, −2.26 to +2.26), Soccer 18
(−0.61, −2.05 to +0.83), College basketball and Other 0. All "no verdict": **nothing is
switched off on the first run.**

### Fixed during the gate

The first real-ledger proof differed from phase 3: the daily-loss limit counted every
settlement since the start of "today" with no end, so with the proof's clock frozen in
October it summed weeks of losses and skipped the strict v3 fill. "Today" is now 00:00 to
24:00 UTC, and only fills since 2026-11-11 (the trader definition) count. With a real
clock the old behaviour could not trigger, but it was wrong.

### Unsure about / reading choices

- **Old-lane no-cash rows** keep that lane's own reason `underdog_lane_nocash` ("apply
  that path"), so once an Underdog cohort is switched off they also appear in clv-report's
  `underdog_lane` cohort, which already pools that lane's no-cash rows by design. They are
  tagged `cohort_nocash` and never feed a cohort verdict.
- The **per-trader daily loss** uses the lanes' worst-point rule over the trader's
  settlements today; the **budget** uses the lanes' bankroll (cash plus open position cost).
- **Grouped batches** (book-scanner arbitrage legs) are outside the switch and the
  per-trader limits; only single strict-v3 signals and the two lanes are gated.
