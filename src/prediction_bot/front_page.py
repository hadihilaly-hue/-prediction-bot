"""The dashboard's front page: four big numbers, the two traders, open bets and the
last results, in plain words. Display only; reads the ledger, never writes it.

Rules for this page: no jargon (no "CLV", "maker", "taker", "cohort", "shadow") and no
ticker codes, except as the fallback name of a market whose team is not mapped. Money
always has a sign and two decimals; prices are cents. Times are written in UTC and
turned into the viewer's local time by the page script (`time[data-ts]`).
"""

from __future__ import annotations

import html
import json
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from prediction_bot.config import Settings
from prediction_bot.teams import _TEAMS, _sport_for_series, team_for_code
from prediction_bot.traders import (
    LEAGUES,
    SINCE,
    TRADER_NAMES,
    UNASSIGNED,
    UNDERDOG_BELOW,
    Bet,
    load_bets,
    scoreboard,
)

STALE_MINUTES = 90
LAST_RESULTS = 10
PRICE_MOVE_LABEL = "Price moved after we bought"
PRICE_MOVE_NOTE = "Above zero means the bot bought at a good price."


def money(value: float | Decimal) -> str:
    v = float(value)
    return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def cents(price: Decimal | float | None) -> str:
    return "–" if price is None else f"{float(price) * 100:.0f}¢"


def _e(text: object) -> str:
    return html.escape(str(text))


def _time(at: datetime | None) -> str:
    if at is None:
        return "–"
    utc = at.astimezone(timezone.utc)
    return f'<time data-ts="{utc.isoformat()}">{utc:%a %b %d, %H:%M} UTC</time>'


def _cls(value: float) -> str:
    return "good" if value > 0 else "bad" if value < 0 else ""


def outcome_name(ticker: str, side: str, subtitle: str | None = None) -> str:
    """'Napoli to win', 'Napoli not to win', 'Draw', 'No draw'; the ticker when unmapped."""
    event, _, code = ticker.rpartition("-")
    series = event.split("-", 1)[0]
    if code.upper() in {"TIE", "DRAW"}:
        return "Draw" if side == "yes" else "No draw"
    sport = _sport_for_series(series)
    team_id = team_for_code(series, code, subtitle)
    if sport is None or team_id is None:
        return ticker if side == "yes" else f"{ticker} (NO)"
    names = _TEAMS[sport][team_id]["odds_names"]
    name = names[0] if names else team_id.replace("-", " ").title()
    return f"{name} to win" if side == "yes" else f"{name} not to win"


def _event_titles(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {
            str(e): str(t)
            for e, t in conn.execute("SELECT event_ticker,title FROM event_titles")
            if t
        }
    except sqlite3.OperationalError:
        return {}


def _subtitles(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {str(t): str(s) for t, s in conn.execute("SELECT ticker,subtitle FROM markets") if s}
    except sqlite3.OperationalError:
        return {}


def _trader(bet: Bet) -> str:
    if bet.created_at is None or bet.created_at < SINCE:
        return "Before the traders"
    return TRADER_NAMES[bet.trader] if bet.trader != UNASSIGNED else TRADER_NAMES[UNASSIGNED]


def _bet_row(
    bet: Bet, subtitles: dict[str, str], *, result: bool, games: dict[str, str] | None = None
) -> str:
    what = _e(outcome_name(bet.ticker, bet.side, subtitles.get(bet.ticker)))
    game = (games or {}).get(bet.event)
    if game:
        what += f'<br><small class="muted">{_e(game)}</small>'
    cells = [
        ("What", what, "what"),
        ("League", _e(bet.league), ""),
        ("Paid", cents(bet.price), "num"),
        ("At stake", money(bet.cost)[1:], "num"),
        ("Game", _time(bet.commence), ""),
        ("Trader", _e(_trader(bet)), ""),
    ]
    if result:
        won = bet.won
        pill = '<span class="pill won">Won</span>' if won else '<span class="pill lost">Lost</span>'
        cells.append(("Result", pill, ""))
        pnl = float(bet.pnl or 0)
        cells.append(("Profit", f'<span class="{_cls(pnl)}">{money(pnl)}</span>', "num"))
    return (
        '<div class="fr">'
        + "".join(
            f'<span class="{cls}" data-l="{label}">{value}</span>' for label, value, cls in cells
        )
        + "</div>"
    )


def _bet_head(result: bool) -> str:
    labels = ["What", "League", "Paid", "At stake", "Game", "Trader"]
    if result:
        labels += ["Result", "Profit"]
    return '<div class="fr fh">' + "".join(f"<span>{lab}</span>" for lab in labels) + "</div>"


def _sparkline(points: Sequence[tuple[str, float]]) -> str:
    if len(points) < 2:
        return '<p class="hint">Not enough settled bets for a line yet.</p>'
    values = [0.0] + [v for _, v in points]
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    w, h = 300, 60
    xy = [(i * w / (len(values) - 1), h - (v - lo) / span * h) for i, v in enumerate(values)]
    zero = h - (0 - lo) / span * h
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    color = "var(--good)" if values[-1] >= 0 else "var(--bad)"
    return (
        f'<svg class="spark" viewBox="0 0 {w} {h}" preserveAspectRatio="none" '
        f'aria-label="Settled profit over time">'
        f'<line x1="0" x2="{w}" y1="{zero:.1f}" y2="{zero:.1f}" class="zero"/>'
        f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="2"/></svg>'
    )


def _move(s: dict[str, Any]) -> str:
    if s["move"] is None:
        return "–"
    ci = s["move_ci95"]
    rng = "" if ci is None else f" (range {ci[0]:+.1f}¢ to {ci[1]:+.1f}¢)"
    return f"{s['move']:+.1f}¢{rng}"


def _verdict_cls(text: str) -> str:
    return "good" if text == "Working" else "bad" if text == "Not working" else "muted"


_LEAGUE_LABELS = (
    "Bets",
    "Open",
    "Wins",
    "Wins implied",
    "Profit",
    "Graded games",
    PRICE_MOVE_LABEL,
    "Verdict",
    "Cash",
)


def short_verdict(text: str) -> str:
    """Table form: 'Too early to tell (7 of 30 games)' -> 'Too early (7/30)'."""
    if text.startswith("Too early to tell ("):
        inner = text.removeprefix("Too early to tell (").rstrip(")")
        if " of " in inner:
            n, rest = inner.split(" of ", 1)
            return f"Too early ({n}/{rest.split()[0]})"
        return "Too early (range crosses 0)"
    return text


def _league_cells(name: str, s: dict[str, Any]) -> str:
    move = "–" if s["move"] is None else f"{s['move']:+.1f}¢"
    values = (
        s["bets"],
        s["open"],
        s["wins"],
        f"{s['implied_wins']:.1f}",
        f'<span class="{_cls(s["profit"])}">{money(s["profit"])}</span>',
        s["graded_games"],
        move,
        f'<span class="{_verdict_cls(s["verdict"])}" title="{_e(s["verdict"])}">'
        f"{_e(short_verdict(s['verdict']))}</span>",
        _e(s.get("cash", "On")),
    )
    return f'<span class="what" data-l="League">{_e(name)}</span>' + "".join(
        f'<span data-l="{label}">{value}</span>'
        for label, value in zip(_LEAGUE_LABELS, values, strict=True)
    )


def _league_table(groups: Sequence[dict[str, Any]]) -> str:
    head = (
        '<div class="lr fh"><span>League</span>'
        + "".join(f"<span>{_e(label)}</span>" for label in _LEAGUE_LABELS)
        + "</div>"
    )
    body = ""
    for g in groups:
        only = g["leagues"][0]["league"] if len(g["leagues"]) == 1 else None
        if only == g["group"]:
            body += f'<div class="lr sub">{_league_cells(g["group"], g["subtotal"])}</div>'
            continue
        leagues = "".join(
            f'<div class="lr">{_league_cells(league["league"], league)}</div>'
            for league in g["leagues"]
        )
        body += (
            f'<details class="grp"><summary class="lr sub">'
            f"{_league_cells(g['group'] + ' (all)', g['subtotal'])}</summary>{leagues}</details>"
        )
    if not body:
        return '<p class="hint">No bets yet.</p>'
    return f'<div class="leagues">{head}{body}</div>'


def _trader_card(t: dict[str, Any]) -> str:
    profit = t["profit"]
    return (
        f'<div class="trader"><h3>{_e(t["name"])}</h3><p class="hint">{_e(t["rule"])}. '
        f"Fake bankroll for display: $1,000 plus this trader's settled profit.</p>"
        f'<div class="tstats">'
        f'<div><div class="k">Fake bankroll</div><div class="v">{money(t["bankroll"])[1:]}</div></div>'
        f'<div><div class="k">Settled profit</div><div class="v {_cls(profit)}">{money(profit)}</div></div>'
        f'<div><div class="k">Bets</div><div class="v">{t["bets"]}</div>'
        f'<div class="d">{t["open"]} open, {t["settled"]} settled</div></div>'
        f'<div><div class="k">Wins</div><div class="v">{t["wins"]}</div>'
        f'<div class="d">prices implied {t["implied_wins"]:.1f} wins</div></div>'
        f"</div>"
        f'<p class="move"><b>{PRICE_MOVE_LABEL}:</b> {_move(t)} over {t["graded_games"]} '
        f'graded games. <span class="{_verdict_cls(t["verdict"])}"><b>{_e(t["verdict"])}</b>'
        f'</span><br><span class="hint">{PRICE_MOVE_NOTE}</span></p>'
        f"{_sparkline(t['profit_line'])}"
        f"{_league_table(t['groups'])}{''.join(t.get('since_off', []))}</div>"
    )


def _add_cash(conn: sqlite3.Connection, settings: Settings, board: dict[str, Any]) -> None:
    """The Cash column (cohort_switch.py) and, for a switched-off cohort, the grade of
    its no-cash entries since ("since switched off"), which never feeds a verdict."""
    from prediction_bot.cohort_switch import cash_label, cash_state, nocash_since_off

    since_off = nocash_since_off(conn)
    for trader, t in board["traders"].items():
        lines = []
        for g in t["groups"]:
            state = cash_state(conn, settings, trader, g["group"])
            label = cash_label(state)
            g["subtotal"]["cash"] = label
            for league in g["leagues"]:
                league["cash"] = label
            if state["state"] != "on":
                c = since_off.get((trader, g["group"]))
                grade = "–" if c is None or c["mean"] is None else f"{c['mean']:+.1f}¢"
                games = 0 if c is None else c["games"]
                lines.append(
                    f'<p class="hint">{_e(g["group"])}, since switched off: {games} games, '
                    f"grade {grade} (bets made without cash; not part of any verdict).</p>"
                )
        t["since_off"] = lines


def front_top(conn: sqlite3.Connection, starting_cash: Decimal, now: datetime) -> str:
    """The last-run line (for the header) is separate: see `last_run_html`."""
    bets = load_bets(conn, since=None)
    settled = [b for b in bets if b.settled]
    profit = sum((float(b.pnl or 0) for b in settled), 0.0)
    week = sum(
        (
            float(b.pnl or 0)
            for b in settled
            if b.settled_at is not None and b.settled_at >= now - timedelta(days=7)
        ),
        0.0,
    )
    open_bets = [b for b in bets if not b.settled]
    stake = sum((float(b.cost) for b in open_bets), 0.0)
    wins = sum(1 for b in settled if b.won)
    implied = sum((float(b.price or 0) for b in settled), 0.0)
    value = float(starting_cash) + profit
    direction = "up" if week >= 0 else "down"
    return (
        '<section class="block" id="front"><div class="big4">'
        f'<div class="stat"><div class="k">Account value</div><div class="v">${value:,.2f}</div>'
        f'<div class="d">{direction} ${abs(week):,.2f} this week</div></div>'
        f'<div class="stat"><div class="k">Settled profit</div>'
        f'<div class="v {_cls(profit)}">{money(profit)}</div>'
        f'<div class="d">starting cash ${float(starting_cash):,.2f}</div></div>'
        f'<div class="stat"><div class="k">Open bets</div><div class="v">{len(open_bets)}</div>'
        f'<div class="d">${stake:,.2f} at stake</div></div>'
        f'<div class="stat"><div class="k">Record</div><div class="v">{wins}–{len(settled) - wins}'
        f'</div><div class="d">prices implied {implied:.1f} wins</div></div>'
        "</div></section>"
    )


HISTORY_URL = "https://github.com/hadihilaly-hue/-prediction-bot/blob/main/docs/SETTINGS_HISTORY.md"


def golive_html(conn: sqlite3.Connection, settings: Settings) -> str:
    """'Is anything ready for real money?': a checklist per trader and league."""
    from prediction_bot.golive import CHECK_LABELS, READY, golive_table

    table = golive_table(conn, settings)
    head = (
        '<div class="gr fh"><span>Trader and league</span>'
        + "".join(f"<span>{_e(label)}</span>" for label in CHECK_LABELS.values())
        + "<span>Verdict</span></div>"
    )
    rows = ""
    for r in table["rows"]:
        cls = "good" if r["status"] == READY else "bad" if r["status"] == "Not working" else "muted"
        cells = "".join(
            f'<span data-l="{_e(label)}" class="{"good" if r["checks"][k]["ok"] else ""}">'
            f"{'✓' if r['checks'][k]['ok'] else '✗'} {_e(r['checks'][k]['text'])}</span>"
            for k, label in CHECK_LABELS.items()
        )
        rows += (
            f'<div class="gr{" sub" if r["league"] == "All leagues" else ""}">'
            f'<span class="what" data-l="Row">{_e(r["name"])} · {_e(r["league"])}</span>'
            f'{cells}<span data-l="Verdict" class="{cls}"><b>{_e(r["status"])}</b></span></div>'
        )
    return (
        '<section class="block" id="golive"><h2>Is anything ready for real money?</h2>'
        f'<p class="story"><b>{_e(table["headline"])}</b></p>'
        '<p class="hint">This checklist never turns anything on: live trading stays off. '
        f"A row is ready only with {table['min_games']}+ graded games, all under the current "
        "settings (or under settings whose changes do not touch that trader), the whole 95% "
        "range of the price move after fees above zero, "
        f"{table['min_settled']}+ settled bets with wins at or above what the prices implied, "
        "and its cash not switched off. Thresholds: PBOT_GOLIVE_MIN_GAMES="
        f"{table['min_games']}, PBOT_GOLIVE_MIN_SETTLED={table['min_settled']}. Current "
        f"settings version: {_e(table['current_version'])} "
        f'(<a href="{HISTORY_URL}">settings history</a>).</p>'
        f'<div class="golive">{head}{rows}</div></section>'
    )


def front_rest(conn: sqlite3.Connection, settings: Settings | None = None) -> str:
    from prediction_bot.settings_versions import coverage_line

    board = scoreboard(conn)
    _add_cash(conn, settings or Settings(), board)
    traders = "".join(_trader_card(t) for t in board["traders"].values())
    bets = load_bets(conn, since=None)
    subtitles = _subtitles(conn)
    far = datetime.max.replace(tzinfo=timezone.utc)
    open_bets = sorted((b for b in bets if not b.settled), key=lambda b: (b.commence or far, b.id))
    done = sorted(
        (b for b in bets if b.settled),
        key=lambda b: (b.settled_at or SINCE, b.id),
        reverse=True,
    )
    games = _event_titles(conn)
    open_rows = "".join(_bet_row(b, subtitles, result=False, games=games) for b in open_bets)
    first = "".join(_bet_row(b, subtitles, result=True, games=games) for b in done[:LAST_RESULTS])
    # The full list is built by the page script from the bets already in the page's
    # data (D.trades) when it is opened; only the outcome names are added here.
    names = {
        b.ticker + ":" + b.side: outcome_name(b.ticker, b.side, subtitles.get(b.ticker))
        + (f" ({games[b.event]})" if b.event in games else "")
        for b in done
    }
    meta = {
        "names": names,
        "leagues": {series: name for series, (name, _g) in LEAGUES.items()},
        "since": SINCE.isoformat(),
        "underdog_below": float(UNDERDOG_BELOW),
    }
    meta_attr = html.escape(json.dumps(meta, separators=(",", ":")), quote=True)
    more = (
        f'<details class="more" id="showall" data-meta="{meta_attr}"><summary>Show all ('
        f'{len(done)})</summary><div class="frs" id="showallrows"></div></details>'
        if len(done) > LAST_RESULTS
        else ""
    )
    return (
        '<section class="block" id="traders"><h2>Two traders</h2>'
        f'<p class="hint">Every bet with paper cash since {board["since"]} belongs to one '
        "trader, by the price paid.</p>"
        f'<p class="hint">Settings version: all. {_e(coverage_line(board["versions"]))} '
        f'See the <a href="{HISTORY_URL}">settings history</a>.</p>'
        f'<div class="traders">{traders}</div></section>'
        + (golive_html(conn, settings) if settings is not None else "")
        + '<section class="block" id="frontopen"><h2>Open bets</h2>'
        '<p class="hint">Sorted by game time, shown in your local time.</p>'
        + (
            f'<div class="frs">{_bet_head(False)}{open_rows}</div>'
            if open_rows
            else '<p class="hint">No open bets.</p>'
        )
        + "</section>"
        '<section class="block" id="frontresults"><h2>Last 10 results</h2>'
        + (
            f'<div class="frs">{_bet_head(True)}{first}</div>{more}'
            if first
            else '<p class="hint">No results yet.</p>'
        )
        + "</section>"
    )


def last_run_html(conn: sqlite3.Connection, now: datetime) -> str:
    row = conn.execute("SELECT MAX(ran_at) FROM runs").fetchone()
    at = None
    if row and row[0]:
        try:
            at = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
        except ValueError:
            at = None
    if at is None:
        return '<div class="lastrun stale">Last run: never</div>'
    stale = now - at > timedelta(minutes=STALE_MINUTES)
    return (
        f'<div class="lastrun{" stale" if stale else ""}" data-stale-min="{STALE_MINUTES}">'
        f"Last run: {_time(at)}</div>"
    )


FRONT_CSS = """
  .lastrun { font-size:12px; color:#c5cad3; margin:0 0 6px; }
  .lastrun.stale { color:#1d2330; background:var(--warnbg); display:inline-block;
                   padding:2px 8px; border-radius:6px; font-weight:600; }
  .big4 { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
  .big4 .stat .v { font-size:28px; }
  .traders { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(440px,100%),1fr)); gap:16px; }
  .trader { border:1px solid var(--line); border-radius:12px; padding:14px; min-width:0; }
  .trader h3 { margin:0 0 2px; }
  .tstats { display:grid; grid-template-columns:repeat(2,1fr); gap:10px; margin:8px 0; }
  .tstats .k { color:var(--muted); font-size:13px; } .tstats .v { font-size:22px; font-weight:700; }
  .tstats .d { color:var(--muted); font-size:12px; }
  .move { font-size:14px; margin:6px 0; }
  svg.spark { height:60px; margin:4px 0 10px; }
  svg.spark .zero { stroke:var(--line); stroke-dasharray:4 3; }
  .leagues { font-size:13px; }
  .lr, .fr { display:grid; gap:6px; padding:6px 4px; border-bottom:1px solid var(--line);
             align-items:center; }
  .lr { grid-template-columns:1.4fr repeat(4,minmax(0,.55fr)) minmax(0,1fr) minmax(0,.6fr) minmax(0,.75fr) minmax(0,1.15fr) minmax(0,.9fr); }
  .lr span:not(.what) { white-space:nowrap; }
  .lr.fh span { white-space:normal; }
  .lr.sub { font-weight:600; }
  .fr { grid-template-columns:2fr 1.1fr .6fr .8fr 1.3fr 1.1fr; }
  #frontresults .fr { grid-template-columns:2fr 1.1fr .6fr .8fr 1.3fr 1.1fr .7fr .9fr; }
  .fh { color:var(--muted); font-weight:600; font-size:12px; }
  .lr span, .fr span { min-width:0; overflow-wrap:anywhere; }
  .fr .num { text-align:right; }
  details.grp { border:0; padding:0; margin:0; }
  details.grp > summary { list-style:none; font-weight:600; padding:6px 4px; }
  details.grp > summary::-webkit-details-marker { display:none; }
  details.grp > summary .what::before { content:"▸ "; color:var(--muted); }
  details.grp[open] > summary .what::before { content:"▾ "; }
  details.grp .lr .what { padding-left:14px; }
  details.more { border:0; padding:0; }
  .golive { font-size:13px; }
  .gr { display:grid; gap:6px; padding:6px 4px; border-bottom:1px solid var(--line);
        grid-template-columns:1.3fr .8fr 1.6fr 1.3fr 1.3fr .5fr .7fr; align-items:start; }
  .gr.sub { font-weight:600; }
  .gr span { min-width:0; overflow-wrap:anywhere; }
  details.diagnose { background:var(--card); border:1px solid var(--line); border-radius:14px;
                     padding:0 16px; }
  details.diagnose > summary { font-size:18px; padding:16px 0; }
  details.diagnose > section, details.diagnose > div { margin-bottom:20px; }
  @media (max-width: 640px) {
    .big4 { grid-template-columns:repeat(2,1fr); }
    .fh { display:none; }
    .lr, .fr, #frontresults .fr { grid-template-columns:1fr 1fr; }
    .gr { grid-template-columns:1fr; }
    .gr span[data-l]:not(.what)::before { content:attr(data-l) ": "; color:var(--muted); font-size:12px; }
    .lr .what, .fr .what { grid-column:1 / -1; }
    .lr span[data-l]:not(.what)::before, .fr span[data-l]:not(.what)::before {
      content:attr(data-l) ": "; color:var(--muted); font-size:12px; }
    .fr .num { text-align:left; }
    .lr span:not(.what) { white-space:normal; }
  }
"""

FRONT_JS = """
(function () {
  document.querySelectorAll('time[data-ts]').forEach(function (el) {
    var d = new Date(el.getAttribute('data-ts'));
    if (!isNaN(d)) el.textContent = d.toLocaleString(undefined, {weekday:'short', month:'short', day:'numeric', hour:'numeric', minute:'2-digit'});
  });
  var lr = document.querySelector('.lastrun time[data-ts]');
  if (lr) {
    var age = (Date.now() - new Date(lr.getAttribute('data-ts')).getTime()) / 60000;
    if (age > 90) lr.parentNode.classList.add('stale');
  }
  var all = document.getElementById('showall');
  if (all) all.addEventListener('toggle', function () {
    var box = document.getElementById('showallrows');
    if (!all.open || box.childElementCount) return;
    var meta = JSON.parse(all.getAttribute('data-meta'));
    var data = JSON.parse(document.getElementById('data').textContent);
    var esc = function (s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;'); };
    var money = function (v) { return (v < 0 ? '-' : '+') + '$' + Math.abs(v).toFixed(2); };
    var when = function (iso) { var d = new Date(iso); return isNaN(d) ? '–' : d.toLocaleString(undefined, {weekday:'short', month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}); };
    var since = new Date(meta.since).getTime();
    var rows = (data.trades || []).filter(function (t) { return t.result; });
    rows.sort(function (a, b) { return String(b.settled_at).localeCompare(String(a.settled_at)); });
    var cells = function (label, value, cls) { return '<span class="' + (cls || '') + '" data-l="' + label + '">' + value + '</span>'; };
    box.innerHTML = '<div class="fr fh"><span>What</span><span>League</span><span>Paid</span><span>At stake</span><span>Game</span><span>Trader</span><span>Result</span><span>Profit</span></div>' + rows.map(function (t) {
      var series = String(t.ticker).split('-')[0];
      var created = new Date(String(t.when).indexOf('+') > 0 || /Z$/.test(t.when) ? t.when : t.when + 'Z').getTime();
      var trader = created < since ? 'Before the traders' : (t.price < meta.underdog_below ? 'Underdog trader' : 'Edge trader');
      var won = t.result === t.side;
      return '<div class="fr">' + cells('What', esc(meta.names[t.ticker + ':' + t.side] || t.ticker), 'what') +
        cells('League', esc(meta.leagues[series] || series)) + cells('Paid', Math.round(t.price * 100) + '¢', 'num') +
        cells('At stake', '$' + Number(t.cost).toFixed(2), 'num') + cells('Game', t.commence ? when(t.commence) : '–') +
        cells('Trader', trader) + cells('Result', won ? '<span class="pill won">Won</span>' : '<span class="pill lost">Lost</span>') +
        cells('Profit', '<span class="' + (t.pnl > 0 ? 'good' : t.pnl < 0 ? 'bad' : '') + '">' + money(t.pnl) + '</span>', 'num') + '</div>';
    }).join('');
  });
  if (window.matchMedia && window.matchMedia('(min-width: 641px)').matches) {
    document.querySelectorAll('details.grp').forEach(function (d) { d.open = true; });
  }
})();
"""
