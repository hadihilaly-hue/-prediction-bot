# Per-league cash switch and per-trader limits

A paper betting change. It does nothing in live mode, never raises a stake and never
loosens a rule. Thresholds, fees, the entry window, stake sizes and which sides are picked
are unchanged.

## The two traders and ten cohorts

The traders and league groups are the dashboard's (`src/prediction_bot/traders.py`):
the **Underdog** trader holds cash bets priced under 27c, the **Edge** trader 27c and up;
the league groups are NFL, College football, College basketball, Soccer and Other. A
**cohort** is one trader in one league group, so there are ten.

## Part 1: the cash switch

At the start of every paper cycle the bot grades every cohort from the bets it actually
placed with cash since 2026-11-11, by how Kalshi's price moved between our buy and 5
minutes before kickoff, with the same 95% range as everywhere else (each game counted
once). Bets made without cash and near misses ("looks") never count.

- **Rejected**: 30 or more graded games and the whole range below zero.
- **Supported**: 30 or more graded games and the whole range above zero.
- Anything else: no verdict.

With `PBOT_COHORT_SWITCH=auto` (the workflow default), the first time a cohort is
rejected it is written to the `cohort_switch` table (when, games, grade and range) and its
cash is switched off. From then on every entry in that cohort is made **without cash**:
the same pick, at the same price and under the same fill rule, recorded and graded like
any other row, but it moves no cash, uses no budget, opens no position and never counts
toward profit. Each such entry is also logged as a `cohort_rejected` block.

- Old underdog lane: its existing no-cash path (as in its shadow mode).
- Sharp lane and strict v3: booked in `shadow_decisions` under reason `cohort_nocash`
  (a resting order becomes a no-cash order whose fill is booked there).
- All of them are tagged `no_cash` and `cohort_nocash`.

A switched-off cohort **stays off** even if later grades drift back. Only a person can put
it back on cash.

A cohort with no verdict, or a supported one, is untouched.

**On the dashboard** each trader card's league table has a **Cash** column: "On",
"Off since <date> (rejected: N games, grade X)", or "Forced on". For a switched-off cohort
a line under the table shows how its no-cash entries have graded since ("since switched
off: N games, grade X"), so you can see whether the switch was right. Those rows never
feed a verdict. The go-live checklist's "Cash" item reads the same switch.

### How to turn the switch off

Set the repository Variable `PBOT_COHORT_SWITCH` to `off` (the code default). Nothing is
switched off and nothing new is written to `cohort_switch`.

### How to force a cohort back on cash

Set the repository Variable `PBOT_COHORT_FORCE_CASH` to a comma list of
`trader:group`, for example `underdog:soccer,edge:nfl`. Traders are `underdog` and
`edge`; groups are `nfl`, `college-football`, `college-basketball`, `soccer`, `other`.
Only the named cohorts get cash back; the record of the switch stays in the table (the
dashboard shows "Forced on"). Remove the name to switch it off again. This change does
not set the Variable.

## Part 2: limits per trader

On top of each lane's own limits (which are unchanged), each trader now has its own,
across every lane that feeds it:

- `PBOT_TRADER_MAX_DAILY_LOSS` (default $50): when the trader's settled profit today
  (UTC) has reached −$50 at its worst point, its further entries this cycle are skipped
  (`trader_daily_loss` block).
- `PBOT_TRADER_MAX_OPEN_FRACTION` (default 0.60): the trader's unsettled cash bets plus
  its open cash orders may use at most 60% of the bankroll; an entry that would go over
  is skipped (`trader_budget` block), and so are that trader's later entries in the cycle.

One trader tripping never stops the other. Entries of a switched-off cohort move no cash,
so these limits do not apply to them.

The owner chose 0.60 after a replay of the ledger of 2026-12-09
(`scripts/replay_trader_guards.py`): at 0.30 the budget limit would have blocked 370 of
1,128 entries since 2026-11-11 (40 of 121 real bets); at 0.60 only the daily loss limit
fires, on 2 resting orders on 2026-11-28, neither of which became a bet.

## Settings

| Setting | Code default | Workflow default |
|---|---|---|
| `PBOT_COHORT_SWITCH` | off | auto |
| `PBOT_COHORT_FORCE_CASH` | (empty) | (empty) |
| `PBOT_TRADER_MAX_DAILY_LOSS` | 50 | 50 |
| `PBOT_TRADER_MAX_OPEN_FRACTION` | 0.60 | 0.60 |

All four are betting settings, so a change to any of them starts a new settings version.
