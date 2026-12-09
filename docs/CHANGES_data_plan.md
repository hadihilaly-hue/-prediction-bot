# Data plan: a settings version on every bet, and the go-live test

Recording and display only. No setting's value changes, and which bets are placed, their
price, size, timing and cash are unchanged (the no-betting-change test still passes).

## Why

The goal is a clean year of paper data in every league, then a decision in October 2027
about real money. Two things got in the way: settings changed often and nothing recorded
when, so bets made under different settings were mixed in every table; and there was no
written test for "good enough to go live".

## Part 1: settings versions

- **What counts as a betting setting.** `src/prediction_bot/settings_versions.py` lists
  every setting that can change which bets are picked, their price, size, timing or cash
  (`BETTING`): the rules version, minimum edges, v2/v3 edge and price rules, the entry
  window, devig method, reference rules, disabled sports, both lanes' mode, bands, edges,
  order life, stakes and limits, sizing, order size limits, kill switch and loss limits.
  Everything else (paths, API addresses, keys, odds-pull pacing, report options) is in
  `NOT_BETTING`. A test fails if a setting is in neither list, so a new setting cannot be
  forgotten. Keys and other secrets are never stored.
- **Version id.** The betting settings, sorted, are hashed to a short id (10 characters).
  Changing a betting setting changes the id; changing a path or the odds pacing does not.
- **`settings_versions` table.** One row per id: first seen, last seen, the settings as
  JSON, and a one-line diff against the previous version, for example
  `v2_min_net_edge 0.005 -> 0.003`.
- **Every new row is labelled.** Each `pbot paper` run records its version first. From
  then on every new row in runs, fills, paper_orders, shadow_decisions and maker_shadow
  gets that id in a new `settings_version` column (written by small database triggers, so
  no betting code was touched). Older rows stay empty and show as **before versions**.
- **History before versions.** Nothing is guessed: `docs/SETTINGS_HISTORY.md` lists every
  betting-setting change since 2026-11-11 from git history, with the date it reached
  `main`. The dashboard links to it. (Repository Variables are not in git; a change made
  there before this is not on that page.)
- **Reports.** `pbot clv-report` and `pbot traders` take `--settings-version <id|current|all>`
  (default all) and print which versions the numbers cover and how many bets each holds.
  The front page's two-trader section shows the same "Covers:" line.

## Part 2: "Is anything ready for real money?"

A checklist on the front page, under the two traders, with one row per trader (all
leagues) and per trader and league. A row is **Ready** only when all five hold:

1. 100 or more graded games (`PBOT_GOLIVE_MIN_GAMES`, default 100).
2. All of those bets were made under the current settings version, or under versions whose
   changes do not touch that trader. The row says which. Bets from before versions fail
   this item, since what they ran under is not recorded.
   (The old underdog lane's own settings only touch the Underdog trader; every other
   betting setting can touch both, because the sharp lane and strict v3 buy at any price.)
3. The price move after buying, after the entry fee, has its whole 95% range (each game
   counted once) above zero.
4. At least 60 settled bets (`PBOT_GOLIVE_MIN_SETTLED`, default 60), with wins at or above
   what the entry prices implied.
5. The trader's cash is not switched off in that league group (no switch exists yet).

Each item shows where it stands ("41 of 100 games", "range -0.8¢ to +1.9¢"). The row's
verdict is **Ready**, **Not working** (30+ graded games and the whole range after fees
below zero, the repo's evidence rule) or **Not yet**. One sentence above the table says
"Nothing is ready yet" or lists what is ready. The thresholds are printed on the page.

This section never turns anything on. Live trading stays off, and the page says so.

## Commands and settings

- `pbot clv-report --settings-version <id|current|all>`
- `pbot traders --settings-version <id|current|all>`
- `PBOT_GOLIVE_MIN_GAMES` (100), `PBOT_GOLIVE_MIN_SETTLED` (60): display thresholds only.
