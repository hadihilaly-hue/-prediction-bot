# Dashboard: a clear front page, and two traders

A display change. It does not change which bets are placed, their size, fills, cash,
budgets, limits or any threshold, and rendering the page or running `pbot traders` writes
nothing to the ledger (tested).

## Update, Dec 10 2026: live scores on open bets

Each open bet's "Game time" cell now shows the game's live score once it starts:
a "Live" tag with both teams' scores and the clock (for example "2nd 0:31" or "67'"),
then "Final" with the final score until the bot settles the bet.

- Source: ESPN's free public scoreboard (`site.api.espn.com/apis/site/v2/sports/<league>/scoreboard`),
  fetched by the page itself in the browser. No key, no account, no server change, and the
  bot's betting logic, settings and ledger are untouched.
- When: only for games that started (or start within 10 minutes) in the last 12 hours,
  refreshed every minute while the page is open and visible.
- Matching: the page looks for a game on that league's scoreboard within 3 hours of the
  bet's kickoff whose teams match the game's title (and the bet's own team).
- Leagues: NFL, college football (FBS), NBA, WNBA, men's college basketball (D-I), NHL, MLB, UFC,
  Premier League, La Liga, Ligue 1, Bundesliga, Serie A, Champions League, Europa League,
  Conference League, MLS and Liga MX. Golf (the majors) has no game score, so it shows none.
- If ESPN can't be reached from the browser, or refuses the request, the row just keeps its
  game time and the "Started, waiting for result" tag, as before.

## Update, Dec 10 2026: every bet's size and what it could pay

A display change only, like the rest of this page: no bet, setting or ledger row changes.

- **Order of the front page** is now: last run, the four big numbers, account value over
  time, **Open bets**, **Last 10 results**, **Two traders**, then "Is anything ready for
  real money?", which is collapsed to its one-line answer (tap it for the checklist).
- **Open bets** opens with four numbers: how many bets are open, what they cost in total
  (what is lost if they all lose), what they pay if they all win, and the profit if they all
  win. A line explains that each contract pays $1 if its bet wins and nothing if it loses,
  and says when some games hold bets on different outcomes (so not every bet can win).
- Each open bet shows: the bet in plain words, with its league and game under it; the game
  time (with "Started, waiting for result" once kickoff has passed); **Bought** ("12 at
  80¢": contracts and the price of each); **Cost** (contracts times price plus the fee, with
  the fee shown when there is one); **Pays if it wins** (contracts times $1); **Profit if it
  wins** (pays minus cost); and the trader. A total row closes the table.
- Each result shows the same, then **Won** or **Lost**, **Paid out** ($1 per contract on a
  win, $0 on a loss) and **Profit**. A line above sums up the last 10 (won, lost, total
  profit). "Show all" uses the same columns.
- The big **Open bets** number adds "pays $X if all win", and each trader card adds an
  **Open now** line: that trader's open bets, their cost, and what they pay if all win.

The arithmetic is the bot's own (`Ledger.settle`): cost = price x contracts + fee, a win pays
$1 per contract, profit = payout - cost. Tests in `tests/test_front_page_bets.py` check it
against `Ledger.settle`.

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
