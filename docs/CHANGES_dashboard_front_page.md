# Dashboard: a clear front page, and two traders

A display change. It does not change which bets are placed, their size, fills, cash,
budgets, limits or any threshold, and rendering the page or running `pbot traders` writes
nothing to the ledger (tested).

## What you see first

1. **Last run** time, small, at the very top of the header, in your local time. It turns
   into a yellow warning when the last run is more than 90 minutes old (checked again by
   the page when you open it, not only when it was written).
2. **Four big numbers** (two by two on a phone):
   - Account value: starting cash plus settled profit, with "up/down $X this week"
     (profit settled in the last 7 days).
   - Settled profit, green when positive, red when negative.
   - Open bets: how many, and the dollars at stake.
   - Record: wins and losses, with how many wins the prices paid implied (the sum of the
     prices, since a 30c bet wins 30% of the time if the price is right).
3. **Account value over time**: the existing chart, moved up unchanged.
4. **Two traders** (next section), side by side, stacked on a phone.
5. **Open bets**: one row per bet in plain words ("Arsenal to win", "Draw", with the game
   underneath), league, price paid, dollars at stake, game day and time in your local
   time, and which trader holds it. Sorted by game time.
6. **Last 10 results**: the same, plus Won or Lost and the dollars. "Show all" opens the
   full list; it is built in your browser from the bets the page already carries, so the
   page does not carry the list twice.

Everything else is in one collapsed block, **Details for diagnosing the bot**, unchanged
and in the same order: Right now, Is it actually working? (with How much evidence is
there?), Measurement health, the old Open bets and Recent results tables, and the Details
accordions (including Fake books). Nothing was removed.

On a phone (tested at 380px) nothing scrolls sideways: tables on the front page become
stacked cards with a label on each value.

## Two traders

Every bet with paper cash since 2026-11-11 (UTC) belongs to exactly one trader, by the
price paid:

- **Underdog trader**: under 27c. Today that is the old underdog lane's bets and the sharp
  lane's longshot bets.
- **Edge trader**: 27c and up. Today that is the strict v3 bets and the sharp lane's main
  bets.

A bet whose price cannot be read goes on an "Unassigned" line, never dropped. Practice
books and other no-cash rows are not bets with cash and are not counted.

Each trader card shows:

- a **fake bankroll**: $1,000 plus that trader's settled profit (display only, there is
  still one cash account);
- bets placed, open and settled; wins, and the wins the prices implied;
- settled profit, with the same arithmetic as the bot's settlement ($1 per winning
  contract, minus the price and the fee);
- **Price moved after we bought**: the average move of Kalshi's price between our buy and
  5 minutes before kickoff, in cents, with a 95% range that counts each game once. Above
  zero means the bot bought at a good price;
- a verdict: **Working** or **Not working** only with 30 or more graded games and the whole
  range above (or below) zero; otherwise **Too early to tell (N of 30 games)**, or, at 30+
  games with a range that crosses zero, **Too early to tell (N games, range crosses zero)**;
- its own profit line over time;
- a league table: bets, open, wins, wins implied, profit, graded games, price move and
  verdict per league, with a subtotal per league group. On a phone the table shows the
  group subtotals; tap a group to see its leagues.

### Leagues and groups

| League | Series | Group |
|---|---|---|
| NFL | KXNFLGAME | NFL |
| College football | KXNCAAFGAME | College football |
| College basketball | KXNCAAMBGAME | College basketball |
| Premier League, La Liga, Ligue 1, Bundesliga, Serie A, Champions League, Europa League, Conference League, MLS, Liga MX | KXEPLGAME, KXLALIGAGAME, KXLIGUE1GAME, KXBUNDESLIGAGAME, KXSERIEAGAME, KXUCLGAME, KXUELGAME, KXUECLGAME, KXMLSGAME, KXLIGAMXGAME | Soccer |
| NBA, NHL, MLB, UFC | KXNBAGAME, KXNHLGAME, KXMLBGAME, KXUFCFIGHT | Other |

A series not in this list shows under its own ticker in the Other group. The mapping is in
one place: `LEAGUES` in `src/prediction_bot/traders.py`.

## `pbot traders`

Prints the same cards and league tables as text (`--json` for the data). It runs in
`paper.yml` after `pbot report`, and can never fail the run (`|| true`).
