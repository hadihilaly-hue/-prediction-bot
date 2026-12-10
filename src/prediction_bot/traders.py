"""Two traders, leagues and league groups (display only; nothing here writes the ledger).

Every cash paper fill since `SINCE` belongs to exactly one trader, by its entry price:
the Underdog trader under `UNDERDOG_BELOW` (today: underdog_value fills and sharp-lane
`band_longshot` fills), the Edge trader at that price and up (sportsbook_v3 fills and
sharp-lane `band_main` fills). A fill whose price cannot be read is "unassigned", never
dropped. No-cash rows (shadow books, practice resting orders) are not in `fills` and so
stay out of both.

Leagues come from the series ticker (`LEAGUES`); each belongs to one group (`GROUPS`),
used for subtotals and for verdicts single leagues are too small to reach. A series not
in the mapping is shown under its ticker in the Other group.

"Price moved after we bought" is the mean `clv_kalshi` (Kalshi side mid 5 minutes before
kickoff minus our price, cents) over fills with `clv_status='ok'`, with the
game-clustered 95% range of clv_report.py, judged by the same rule: 30+ graded games and
the whole range above zero ("Working") or below it ("Not working").
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from prediction_bot.clv_report import MIN_GAMES, clustered_mean, event_of, verdict
from prediction_bot.results import results_map
from prediction_bot.settings_versions import coverage_line
from prediction_bot.settings_versions import label as version_label

SINCE = datetime(2026, 11, 11, tzinfo=timezone.utc)
UNDERDOG_BELOW = Decimal("0.27")
FAKE_BANKROLL = Decimal("1000")

UNDERDOG = "underdog"
EDGE = "edge"
UNASSIGNED = "unassigned"
TRADERS = (UNDERDOG, EDGE)
TRADER_NAMES = {UNDERDOG: "Underdog trader", EDGE: "Edge trader", UNASSIGNED: "Unassigned"}
TRADER_RULES = {
    UNDERDOG: "Bets priced under 27¢",
    EDGE: "Bets priced 27¢ and up",
    UNASSIGNED: "Bets whose price could not be read",
}

SOCCER = "Soccer"
OTHER = "Other"
GROUPS = ("NFL", "College football", "College basketball", SOCCER, OTHER)
# series ticker -> (league name, league group)
LEAGUES: dict[str, tuple[str, str]] = {
    "KXNFLGAME": ("NFL", "NFL"),
    "KXNCAAFGAME": ("College football", "College football"),
    "KXNCAAMBGAME": ("College basketball", "College basketball"),
    "KXNBAGAME": ("NBA", OTHER),
    "KXNHLGAME": ("NHL", OTHER),
    "KXMLBGAME": ("MLB", OTHER),
    "KXUFCFIGHT": ("UFC", OTHER),
    "KXEPLGAME": ("Premier League", SOCCER),
    "KXLALIGAGAME": ("La Liga", SOCCER),
    "KXLIGUE1GAME": ("Ligue 1", SOCCER),
    "KXBUNDESLIGAGAME": ("Bundesliga", SOCCER),
    "KXSERIEAGAME": ("Serie A", SOCCER),
    "KXUCLGAME": ("Champions League", SOCCER),
    "KXUELGAME": ("Europa League", SOCCER),
    "KXUECLGAME": ("Conference League", SOCCER),
    "KXMLSGAME": ("MLS", SOCCER),
    "KXLIGAMXGAME": ("Liga MX", SOCCER),
}
LEAGUE_ORDER = tuple(name for name, _ in LEAGUES.values())


def series_of(ticker: str) -> str:
    return str(ticker).split("-", 1)[0]


def league_of(ticker: str) -> tuple[str, str]:
    """(league name, league group) for a ticker; an unknown series under its ticker, Other."""
    series = series_of(ticker)
    return LEAGUES.get(series, (series, OTHER))


def trader_of(price: Decimal | None) -> str:
    if price is None or not Decimal(0) <= price <= Decimal(1):
        return UNASSIGNED
    return UNDERDOG if price < UNDERDOG_BELOW else EDGE


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _utc(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


@dataclass(frozen=True)
class Bet:
    """One cash paper fill."""

    id: int
    created_at: datetime | None
    strategy: str
    ticker: str
    side: str
    price: Decimal | None
    count: Decimal
    fee: Decimal
    tags: tuple[str, ...]
    commence: datetime | None
    clv_kalshi: float | None  # cents, only when clv_status='ok'
    result: str | None  # the market's result once the bot settled it
    settled_at: datetime | None
    trader: str
    league: str
    group: str
    settings_version: str = "before versions"

    @property
    def event(self) -> str:
        return event_of(self.ticker)

    @property
    def cost(self) -> Decimal:
        return (self.price or Decimal(0)) * self.count + self.fee

    @property
    def settled(self) -> bool:
        return self.result is not None

    @property
    def won(self) -> bool | None:
        return None if self.result is None else self.result == self.side

    @property
    def pnl(self) -> Decimal | None:
        """Same arithmetic as Ledger.settle: $1 per winning contract minus cost and fee."""
        if self.result is None:
            return None
        return (self.count if self.result == self.side else Decimal(0)) - self.cost


def load_bets(conn: sqlite3.Connection, since: datetime | None = SINCE) -> list[Bet]:
    """Cash fills (all of `fills`) created on/after `since` (None: every fill), with the
    settlement the bot booked. Wins and losses read the final result from
    `market_results` (phase 1) where the bot's settlement row is the same market."""
    present = {str(r[1]) for r in conn.execute("PRAGMA table_info(fills)")}

    def col(name: str) -> str:
        return name if name in present else "NULL"

    settled = {
        str(t): (str(r), _utc(at))
        for t, r, at in conn.execute("SELECT ticker,result,settled_at FROM settlements")
    }
    finals = results_map(conn)
    kickoffs: dict[str, datetime | None] = {}
    with contextlib.suppress(sqlite3.OperationalError):
        kickoffs = {
            str(e): _utc(k)
            for e, k in conn.execute("SELECT event_ticker,kickoff FROM event_kickoffs")
        }
    commence = (
        "COALESCE(commence_time,commence_time_backfill)"
        if "commence_time_backfill" in present
        else col("commence_time")
    )
    out: list[Bet] = []
    for row in conn.execute(
        f"SELECT id,created_at,strategy,ticker,side,price,count,fee,{col('tags')},{commence},"
        f"{col('clv_kalshi')},{col('clv_status')},{col('settings_version')} FROM fills ORDER BY id"
    ):
        (fid, created, strategy, ticker, side, price, count, fee, tags, start, clv, status, ver) = (
            row
        )
        created_at = _utc(created)
        if since is not None and (created_at is None or created_at < since):
            continue
        t = str(ticker)
        price_d = _dec(price)
        league, group = league_of(t)
        settlement = settled.get(t)
        result = None
        if settlement is not None and settlement[0] in ("yes", "no"):
            result = finals.get(t, settlement[0])
        out.append(
            Bet(
                id=int(fid),
                created_at=created_at,
                strategy=str(strategy),
                ticker=t,
                side=str(side),
                price=price_d,
                count=_dec(count) or Decimal(0),
                fee=_dec(fee) or Decimal(0),
                tags=tuple(x for x in str(tags or "").split(",") if x),
                commence=kickoffs.get(event_of(t)) or _utc(start),
                clv_kalshi=(
                    float(_dec(clv) or 0) if status == "ok" and _dec(clv) is not None else None
                ),
                result=result,
                settled_at=None if settlement is None else settlement[1],
                trader=trader_of(price_d),
                league=league,
                group=group,
                settings_version=version_label(ver),
            )
        )
    return out


def verdict_text(games: int, ci95: Sequence[float] | None) -> str:
    word = verdict(games, ci95)
    if word == "supported":
        return "Working"
    if word == "rejected":
        return "Not working"
    if games < MIN_GAMES:
        return f"Too early to tell ({games} of {MIN_GAMES} games)"
    return f"Too early to tell ({games} games, range crosses zero)"


def summarize(bets: Sequence[Bet]) -> dict[str, Any]:
    settled = [b for b in bets if b.settled]
    graded = [b for b in bets if b.clv_kalshi is not None]
    move = clustered_mean([b.clv_kalshi or 0.0 for b in graded], [b.event for b in graded])
    games = len({b.event for b in graded})
    profit = sum((b.pnl or Decimal(0) for b in settled), Decimal(0))
    return {
        "bets": len(bets),
        "open": len(bets) - len(settled),
        "open_cost": float(sum((b.cost for b in bets if not b.settled), Decimal(0))),
        "settled": len(settled),
        "wins": sum(1 for b in settled if b.won),
        "losses": sum(1 for b in settled if b.won is False),
        "implied_wins": float(sum((b.price or Decimal(0) for b in settled), Decimal(0))),
        "profit": float(profit),
        "graded_games": games,
        "graded_bets": len(graded),
        "move": move["mean"],
        "move_ci95": move["ci95"],
        "verdict": verdict_text(games, move["ci95"]),
    }


def profit_line(bets: Sequence[Bet]) -> list[tuple[str, float]]:
    """Cumulative settled profit by settlement time."""
    points = sorted(
        (b.settled_at, float(b.pnl or 0)) for b in bets if b.settled and b.settled_at is not None
    )
    total = 0.0
    out = []
    for at, pnl in points:
        total += pnl
        out.append((at.isoformat(), round(total, 2)))
    return out


def _leagues(bets: Sequence[Bet]) -> list[dict[str, Any]]:
    """Per group: a subtotal and one row per league (mapped leagues in order, then any
    unknown series alphabetically)."""
    groups = []
    for group in GROUPS:
        in_group = [b for b in bets if b.group == group]
        if not in_group:
            continue
        names = {b.league for b in in_group}
        ordered = [n for n in LEAGUE_ORDER if n in names] + sorted(names - set(LEAGUE_ORDER))
        groups.append(
            {
                "group": group,
                "subtotal": summarize(in_group),
                "leagues": [
                    {"league": n, **summarize([b for b in in_group if b.league == n])}
                    for n in ordered
                ],
            }
        )
    return groups


def scoreboard(
    conn: sqlite3.Connection,
    since: datetime | None = SINCE,
    settings_version: str | None = None,
) -> dict[str, Any]:
    """`settings_version`: only bets of that version ("before versions" for unstamped
    ones); None keeps every bet. `versions` says how many bets each version holds."""
    bets = load_bets(conn, since)
    if settings_version is not None:
        bets = [b for b in bets if b.settings_version == settings_version]
    traders: dict[str, Any] = {}
    for trader in (*TRADERS, UNASSIGNED):
        mine = [b for b in bets if b.trader == trader]
        if trader == UNASSIGNED and not mine:
            continue
        card = summarize(mine)
        traders[trader] = {
            "name": TRADER_NAMES[trader],
            "rule": TRADER_RULES[trader],
            **card,
            "bankroll": float(FAKE_BANKROLL) + card["profit"],
            "profit_line": profit_line(mine),
            "groups": _leagues(mine),
        }
    return {
        "since": None if since is None else since.date().isoformat(),
        "min_games": MIN_GAMES,
        "settings_version": settings_version or "all",
        "versions": {
            v: sum(1 for b in bets if b.settings_version == v)
            for v in sorted({b.settings_version for b in bets})
        },
        "all": summarize(bets),
        "traders": traders,
    }


# ------------------------------------------------------------------------------ text


def _money(value: float) -> str:
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def _move(s: dict[str, Any]) -> str:
    if s["move"] is None:
        return "–"
    ci = s["move_ci95"]
    rng = "" if ci is None else f" [{ci[0]:+.1f},{ci[1]:+.1f}]"
    return f"{s['move']:+.1f}¢{rng}"


_HEAD = (
    f"  {'league':<22}{'bets':>5}{'open':>5}{'wins':>5}{'implied':>8}{'profit':>11}"
    f"{'graded':>7}  {'price move':<20}verdict"
)


def _line(name: str, s: dict[str, Any]) -> str:
    return (
        f"  {name:<22}{s['bets']:>5}{s['open']:>5}{s['wins']:>5}{s['implied_wins']:>8.1f}"
        f"{_money(s['profit']):>11}{s['graded_games']:>7}  {_move(s):<20}{s['verdict']}"
    )


def format_traders(board: dict[str, Any]) -> str:
    lines = [
        f"Cash paper fills since {board['since']}. Price move = Kalshi price 5 minutes before "
        f"kickoff minus ours, cents, game-clustered 95% range; Working / Not working only at "
        f"{board['min_games']}+ graded games with the whole range above / below zero.",
        f"Settings version: {board.get('settings_version', 'all')}. "
        + coverage_line(board.get("versions", {})),
        "",
    ]
    for t in board["traders"].values():
        lines.append(
            f"== {t['name']} ({t['rule']}): fake bankroll {_money(t['bankroll'])[1:]} "
            f"(starts at $1,000)"
        )
        lines.append(
            f"  bets {t['bets']} (open {t['open']}, settled {t['settled']}); wins {t['wins']} "
            f"vs {t['implied_wins']:.1f} implied by the prices; settled profit "
            f"{_money(t['profit'])}"
        )
        lines.append(
            f"  price moved after we bought: {_move(t)} over {t['graded_games']} graded games: "
            f"{t['verdict']}"
        )
        lines.append(_HEAD)
        for g in t["groups"]:
            lines.append(_line(f"{g['group']} (all)", g["subtotal"]))
            if len(g["leagues"]) > 1 or g["leagues"][0]["league"] != g["group"]:
                for league in g["leagues"]:
                    lines.append(_line(f"  {league['league']}", league))
        lines.append("")
    a = board["all"]
    lines.append(
        f"All fills: {a['bets']} bets, {a['settled']} settled, {a['wins']} wins, "
        f"profit {_money(a['profit'])}"
    )
    return "\n".join(lines)
