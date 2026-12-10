"""Per-league cash switch and per-trader limits (paper betting change).

**Cohorts** are one trader in one league group (traders.py: Underdog under 27c, Edge 27c
and up; groups NFL, College football, College basketball, Soccer, Other): 10 cohorts.

**Verdicts** come only from bets the bot placed with cash (`fills` since 2026-11-11),
graded by `clv_kalshi` (clv_status = 'ok') with the game-clustered 95% range of
clv_report.py: *rejected* at 30+ graded games with the whole range below zero,
*supported* with it all above zero, no verdict otherwise. No-cash rows and looks
(near misses in `shadow_decisions`) never count.

**The switch** (`PBOT_COHORT_SWITCH`: off | auto). With auto, the verdicts are computed
at the start of each cycle and the first time a cohort is rejected it is written to
`cohort_switch` (state `off`, when, games, mean, range). It stays off even if later grades
drift back, until a person names it in `PBOT_COHORT_FORCE_CASH` (e.g.
`underdog:soccer,edge:nfl`). An entry in a switched-off cohort is made no-cash: the same
pick, price and fill rule, recorded and graded, but no cash, budget or position. It is
tagged `no_cash` and `cohort_nocash` and logged as a `cohort_rejected` block:

- old underdog lane: its own no-cash path (reason `underdog_lane_nocash`);
- sharp lane and strict v3: reason `cohort_nocash` in `shadow_decisions` (a resting order
  is a no-cash paper order whose fill is booked there).

A cohort with no verdict, or a supported one, is untouched. Nothing here raises a stake
or loosens a rule.

**Per-trader limits** on top of each lane's own: `trader_max_daily_loss` (settled loss of
that trader today, worst point, default $50) and `trader_max_open_fraction` (that
trader's unsettled cash fills plus open cash orders, default 60% of the bankroll), for
each trader across every lane that feeds it. When one trips, that trader's further
entries this cycle are skipped with a `trader_daily_loss` or `trader_budget` block; the
other trader is unaffected. Paper only: nothing here runs in live mode.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from prediction_bot.clv_report import clustered_mean, verdict
from prediction_bot.paper.ledger import COHORT_NOCASH_TAG
from prediction_bot.traders import (
    GROUPS,
    SINCE,
    TRADER_NAMES,
    TRADERS,
    league_of,
    load_bets,
    trader_of,
)

if TYPE_CHECKING:
    from prediction_bot.config import Settings
    from prediction_bot.paper.ledger import Ledger

BLOCK_REJECTED = "cohort_rejected"
BLOCK_DAILY = "trader_daily_loss"
BLOCK_BUDGET = "trader_budget"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cohort_switch (
    trader TEXT NOT NULL,
    league_group TEXT NOT NULL,
    state TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    games INTEGER NOT NULL,
    mean TEXT,
    lo TEXT,
    hi TEXT,
    PRIMARY KEY (trader, league_group)
);
"""


def slug(group: str) -> str:
    """'College football' -> 'college-football'."""
    return group.strip().lower().replace(" ", "-").replace("_", "-")


def parse_force(entries: list[str]) -> set[tuple[str, str]]:
    """`underdog:soccer,edge:nfl` -> {('underdog','Soccer'), ('edge','NFL')}; unknown
    names are ignored."""
    by_slug = {slug(g): g for g in GROUPS}
    out = set()
    for entry in entries:
        trader, _, group = entry.strip().partition(":")
        name = by_slug.get(slug(group))
        if trader.strip().lower() in TRADERS and name is not None:
            out.add((trader.strip().lower(), name))
    return out


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def verdicts(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    """Every cohort's grade from its placed cash fills only."""
    bets = load_bets(conn, SINCE)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for trader in TRADERS:
        for group in GROUPS:
            graded = [
                b
                for b in bets
                if b.trader == trader and b.group == group and b.clv_kalshi is not None
            ]
            games = len({b.event for b in graded})
            stats = clustered_mean([b.clv_kalshi or 0.0 for b in graded], [b.event for b in graded])
            out[(trader, group)] = {
                "games": games,
                "mean": stats["mean"],
                "ci95": stats["ci95"],
                "verdict": verdict(games, stats["ci95"]),
            }
    return out


def switched_off(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    """Cohorts recorded as switched off (whether or not forced back on)."""
    try:
        rows = conn.execute(
            "SELECT trader,league_group,decided_at,games,mean,lo,hi FROM cohort_switch "
            "WHERE state='off'"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        (str(t), str(g)): {"decided_at": d, "games": int(n), "mean": m, "lo": lo, "hi": hi}
        for t, g, d, n, m, lo, hi in rows
    }


def refresh(conn: sqlite3.Connection, now: datetime) -> list[tuple[str, str]]:
    """Record cohorts rejected for the first time; returns the newly switched off."""
    ensure_schema(conn)
    known = switched_off(conn)
    new = []
    for key, v in verdicts(conn).items():
        if v["verdict"] != "rejected" or key in known:
            continue
        lo, hi = v["ci95"]
        conn.execute(
            "INSERT OR IGNORE INTO cohort_switch "
            "(trader,league_group,state,decided_at,games,mean,lo,hi) VALUES (?,?,?,?,?,?,?,?)",
            (key[0], key[1], "off", now.isoformat(), v["games"], str(v["mean"]), str(lo), str(hi)),
        )
        new.append(key)
    conn.commit()
    return new


def cash_state(
    conn: sqlite3.Connection, settings: Settings, trader: str, group: str
) -> dict[str, Any]:
    """{'state': 'on' | 'off' | 'forced', ...} for the dashboard and the go-live test."""
    off = switched_off(conn).get((trader, group))
    if off is None:
        return {"state": "on"}
    if (trader, group) in parse_force(settings.cohort_force_cash):
        return {"state": "forced", **off}
    return {"state": "off", **off}


def cash_label(state: dict[str, Any]) -> str:
    if state["state"] == "forced":
        return "Forced on"
    if state["state"] == "off":
        day = str(state["decided_at"])[:10]
        grade = "–" if state.get("mean") in (None, "None") else f"{float(state['mean']):+.1f}¢"
        return f"Off since {day} (rejected: {state['games']} games, grade {grade})"
    return "On"


def nocash_since_off(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    """Grades of the no-cash entries of switched-off cohorts ("since switched off"):
    a comparison only, never part of a verdict."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT ticker,price,clv_kalshi,clv_status FROM shadow_decisions "
            f"WHERE (',' || COALESCE(tags,'') || ',') LIKE '%,{COHORT_NOCASH_TAG},%'"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    grouped: dict[tuple[str, str], list[tuple[str, float | None]]] = {}
    for ticker, price, clv, status in rows:
        try:
            p = Decimal(str(price))
        except ArithmeticError:
            continue
        key = (trader_of(p), league_of(str(ticker))[1])
        value = float(clv) if status == "ok" and clv not in (None, "") else None
        grouped.setdefault(key, []).append((str(ticker).rsplit("-", 1)[0], value))
    for key, items in grouped.items():
        graded = [(e, v) for e, v in items if v is not None]
        stats = clustered_mean([v for _, v in graded], [e for e, _ in graded])
        out[key] = {
            "entries": len(items),
            "games": len({e for e, _ in graded}),
            "mean": stats["mean"],
            "ci95": stats["ci95"],
        }
    return out


# --------------------------------------------------------------------- one cycle


@dataclass
class CycleGate:
    """What a cycle's entries consult: the switched-off cohorts and the trader limits."""

    settings: Settings
    ledger: Ledger
    now: datetime
    off: set[tuple[str, str]] = field(default_factory=set)
    tripped: dict[str, str] = field(default_factory=dict)

    @classmethod
    def start(cls, settings: Settings, ledger: Ledger, now: datetime) -> CycleGate:
        gate = cls(settings, ledger, now.astimezone(timezone.utc))
        if settings.cohort_switch == "auto":
            refresh(ledger.conn, gate.now)
            forced = parse_force(settings.cohort_force_cash)
            gate.off = set(switched_off(ledger.conn)) - forced
        return gate

    def cash_off(self, ticker: str, price: Decimal) -> bool:
        return (trader_of(price), league_of(ticker)[1]) in self.off

    def trader_block(self, ticker: str, price: Decimal, cost: Decimal) -> tuple[str, str] | None:
        """(reason, detail) when this trader's limit stops a cash entry of `cost`."""
        trader = trader_of(price)
        if trader not in TRADERS:
            return None
        if trader in self.tripped:
            return self.tripped[trader], f"{TRADER_NAMES[trader]} stopped earlier this cycle"
        limit = self.settings.trader_max_daily_loss
        if limit is not None:
            low = trader_daily_low(self.ledger, trader, self.now)
            if low <= -limit:
                self.tripped[trader] = BLOCK_DAILY
                return BLOCK_DAILY, f"{TRADER_NAMES[trader]} settled {low:.2f} today"
        bankroll = self.ledger.cash + sum((p.cost for p in self.ledger.positions()), Decimal(0))
        used = trader_open_cost(self.ledger, trader)
        cap = bankroll * self.settings.trader_max_open_fraction
        if used + cost > cap:
            self.tripped[trader] = BLOCK_BUDGET
            return BLOCK_BUDGET, f"open {used:.2f} + {cost:.2f} > {cap:.2f}"
        return None


def trader_open_cost(ledger: Ledger, trader: str) -> Decimal:
    """Unsettled cash fills (since 2026-11-11) plus open cash paper orders of `trader`."""
    total = Decimal(0)
    for price, count, fee in ledger.conn.execute(
        "SELECT f.price,f.count,f.fee FROM fills f LEFT JOIN settlements s "
        "ON s.ticker=f.ticker WHERE s.ticker IS NULL AND f.created_at >= ?",
        (SINCE.date().isoformat(),),
    ):
        p = Decimal(str(price))
        if trader_of(p) == trader:
            total += p * Decimal(str(count)) + Decimal(str(fee))
    for order in ledger.open_paper_orders():
        if "no_cash" in (order.tags or ()) or trader_of(order.price) != trader:
            continue
        total += order.price * order.size + order.maker_fee
    return total


def trader_daily_low(ledger: Ledger, trader: str, now: datetime) -> Decimal:
    """Lowest running total today (UTC, 00:00 to 24:00) of `trader`'s settled fills since
    2026-11-11, in settlement order (the lanes' daily stops use the same worst-point
    rule)."""
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = ledger.conn.execute(
        "SELECT s.ticker,s.result,f.side,f.price,f.count,f.fee FROM settlements s "
        "JOIN fills f ON f.ticker=s.ticker WHERE s.settled_at >= ? AND s.settled_at < ? "
        "AND f.created_at >= ? ORDER BY s.settled_at, s.rowid, f.id",
        (
            day.replace(tzinfo=None).isoformat(),
            (day + timedelta(days=1)).replace(tzinfo=None).isoformat(),
            SINCE.date().isoformat(),
        ),
    ).fetchall()
    total = low = Decimal(0)
    for _ticker, result, side, price, count, fee in rows:
        p = Decimal(str(price))
        if trader_of(p) != trader:
            continue
        n = Decimal(str(count))
        total += (n if result == side else Decimal(0)) - p * n - Decimal(str(fee))
        low = min(low, total)
    return low
