"""Per-game odds pull targets (v5 Phase 3.1).

Every tracked Kalshi event in an eligible feed gets targets at T-24h, T-6h, T-90m and
T-10m (the sharp close Phase 0 scores against). One pull of a feed satisfies every due
target of that feed, so a slate kicking off together costs one credit per target.

Credits: the rotation keeps `odds_entry_share` of each day's budget for 72h+ entry
pulls; plan pulls may spend the rest, highest priority first (T-10m, T-90m, T-6h,
T-24h). A lower-priority target is funded only when the credits left today exceed the
higher-priority pull groups still ahead today. `OddsPacer` remains the hard cap.

Phase 3-E (`calendar` passed, `PBOT_ODDS_RELEASE_CALENDAR=on`): targets come from
`data/release_calendar.json` instead. Feeds with entries get their `kickoff` offsets
(lineups, inactives) and feed-level `clock` targets (status reports) in place of
T-24h/T-6h/T-90m; every feed keeps the T-10m sharp close. Targets of one feed within
20 minutes of each other merge into the higher-priority one, so they cost one credit.
Every row records its `source` (close, kickoff, release, default, grid) so pulls can
be evaluated by why they ran.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING

from prediction_bot import kickoffs
from prediction_bot.config import Settings
from prediction_bot.odds import KALSHI_SERIES_TO_SPORT
from prediction_bot.teams import evaluable_feed, event_teams_mapped

if TYPE_CHECKING:
    from prediction_bot.paper.ledger import Ledger
    from prediction_bot.release_calendar import ReleaseCalendar

from prediction_bot.release_calendar import plan_priority

# name, offset before kickoff, early tolerance, late tolerance, priority (0 = first)
TARGETS: tuple[tuple[str, timedelta, timedelta, timedelta, int], ...] = (
    # The sharp close: books' last update must fall inside kickoff - 20 min.
    ("T-10m", timedelta(minutes=10), timedelta(minutes=10), timedelta(minutes=8), 0),
    ("T-90m", timedelta(minutes=90), timedelta(minutes=30), timedelta(minutes=30), 1),
    ("T-6h", timedelta(hours=6), timedelta(hours=1), timedelta(hours=1), 2),
    ("T-24h", timedelta(hours=24), timedelta(hours=1), timedelta(hours=1), 3),
)
# The sharp close, the quote CLV is scored against. Funded outside the plan allowance.
CLOSE_TARGET = "T-10m"
PLAN_HORIZON = timedelta(hours=26)
SNAPSHOT_MAX_AGE = timedelta(days=2)
GROUP_BUCKET = timedelta(minutes=30)
RESERVE_FRACTION = 0.95

# Phase 3-E (release calendar).
CALENDAR_HORIZON = timedelta(hours=48)
GAME_LOOKAHEAD = timedelta(days=9)  # known games that make a clock target worth paying for
RELEASE_WINDOW = timedelta(minutes=60)  # a release/kickoff/grid target expires after this
MERGE_WINDOW = timedelta(minutes=20)  # same-feed targets this close share one pull
CLOSE_MIN_LEAD = timedelta(minutes=2)  # nothing is taken later than kickoff - 2 min
FEED_EVENT_PREFIX = "feed:"  # event_ticker of feed-level rows (clock and grid targets)
# Credits kept back from plan pulls (same 25 as OddsPacer.MEASURE_RESERVE).
PLAN_HARD_RESERVE = 25


@dataclass(frozen=True)
class PlanPick:
    feed: str
    row_ids: tuple[int, ...]
    priority: int
    # The row the pull is attributed to (highest priority, then earliest window end).
    primary_id: int | None = None
    source: str | None = None


def _utc(value: datetime | str) -> datetime:
    parsed = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None
        else parsed.astimezone(timezone.utc)
    )


def eligible_feeds(conn: sqlite3.Connection) -> set[str]:
    """Feeds whose latest `feed_stats` row is eligible for the entry window."""
    return {
        str(feed)
        for feed, flag in conn.execute(
            "SELECT s.feed,s.eligible FROM feed_stats s WHERE s.computed_at="
            "(SELECT MAX(t.computed_at) FROM feed_stats t WHERE t.feed=s.feed)"
        )
        if int(flag) == 1
    }


def plan_kickoffs(
    conn: sqlite3.Connection,
    feeds: Iterable[str],
    now: datetime,
    horizon: timedelta = PLAN_HORIZON,
) -> dict[str, tuple[str, datetime]]:
    """event_ticker -> (feed, kickoff) for events kicking off within `horizon`.

    Events are those Kalshi listed in the last `SNAPSHOT_MAX_AGE`. The kickoff comes from
    `kickoffs.resolve`: the latest pre-game odds kickoff when the books list the game,
    else Kalshi's `expected_expiration` minus `kickoffs.expiry_offset` (recorded as a
    'kalshi_expiry' estimate here).
    """
    now = _utc(now)
    wanted = {feed for feed in feeds if evaluable_feed(feed)}
    kickoffs.sync_snapshots(conn)
    cutoff = (now - SNAPSHOT_MAX_AGE).isoformat()
    legs: dict[str, set[str]] = {}
    for event_ticker, ticker in conn.execute(
        "SELECT DISTINCT event_ticker,ticker FROM market_snapshots WHERE fetched_at>=?",
        (cutoff,),
    ):
        legs.setdefault(str(event_ticker), set()).add(str(ticker))
    events: dict[str, str] = {}
    expirations: dict[str, tuple[str, str]] = {}
    # Bare columns with MAX(fetched_at) come from the latest snapshot of each event.
    for event_ticker, expiration, fetched_at in conn.execute(
        "SELECT event_ticker,expected_expiration,MAX(fetched_at) FROM market_snapshots "
        "WHERE expected_expiration IS NOT NULL AND fetched_at>=? GROUP BY event_ticker",
        (cutoff,),
    ):
        feed = KALSHI_SERIES_TO_SPORT.get(str(event_ticker).split("-", 1)[0])
        if feed is None or feed not in wanted:
            continue
        # A game whose teams cannot all be mapped can never be linked to the books.
        if not event_teams_mapped(str(event_ticker), legs.get(str(event_ticker), ())):
            continue
        events[str(event_ticker)] = feed
        expirations[str(event_ticker)] = (str(expiration), str(fetched_at))
    kickoffs.observe_kalshi_expiry(conn, expirations, now)
    out: dict[str, tuple[str, datetime]] = {}
    for event_ticker, feed in events.items():
        found = kickoffs.resolve(conn, event_ticker)
        if found is not None and now < found[0] <= now + horizon:
            out[event_ticker] = (feed, found[0])
    return out


STAKE_LOOKBACK = timedelta(days=14)
WOULD_TRADE_LOOKBACK = timedelta(days=7)


def stake_events(conn: sqlite3.Connection, now: datetime) -> set[str]:
    """Events the bot has a stake in, whose T-10m close is worth paying for.

    A paper fill in the last 14 days; an open or filled maker shadow or resting
    paper order (underdog lane) from the last 14 days; or a v3 decision in the last
    7 days that would have traded. These are the rows the sharp close scores
    (`clv_sharp_close`) in a way the evidence uses. Near misses (net edge >= 0 but
    no trade) no longer count: they were about half the paid closes (2026-12-03).
    """
    now = _utc(now)
    recent = (now - STAKE_LOOKBACK).isoformat()
    would = (now - WOULD_TRADE_LOOKBACK).isoformat()
    queries = (
        ("SELECT ticker FROM fills WHERE created_at>=?", recent),
        (
            "SELECT ticker FROM maker_shadow WHERE status IN ('open','filled') AND created_at>=?",
            recent,
        ),
        (
            "SELECT ticker FROM paper_orders WHERE status IN ('open','filled') AND created_at>=?",
            recent,
        ),
        (
            "SELECT ticker FROM shadow_decisions WHERE rules_version='v3' AND created_at>=? "
            "AND would_trade=1",
            would,
        ),
    )
    events: set[str] = set()
    for sql, since in queries:
        try:
            rows = conn.execute(sql, (since,)).fetchall()
        except sqlite3.OperationalError:  # an older ledger without the table
            continue
        events.update(str(ticker).rsplit("-", 1)[0] for (ticker,) in rows if ticker)
    return events


def _close_allowed(conn: sqlite3.Connection, event_ticker: str, feed: str) -> bool:
    """No T-10m close for NCAAF from a Kalshi estimate (its expirations are placeholders)."""
    if feed != "americanfootball_ncaaf":
        return True
    return kickoffs.resolve_odds(conn, event_ticker) is not None


def supersede_unevaluable(ledger: Ledger) -> int:
    """Still-planned rows that can never pay off: feeds v3 cannot evaluate
    ('unevaluable_feed') and per-event rows whose team legs do not all map
    ('unmapped_teams'). Returns rows changed."""
    changed = 0
    for feed in {
        str(f)
        for (f,) in ledger.conn.execute(
            "SELECT DISTINCT feed FROM pull_plan WHERE status='planned'"
        )
    }:
        if not evaluable_feed(feed):
            changed += ledger.conn.execute(
                "UPDATE pull_plan SET status='superseded',note='unevaluable_feed' "
                "WHERE status='planned' AND feed=?",
                (feed,),
            ).rowcount
    events = [
        str(e)
        for (e,) in ledger.conn.execute(
            "SELECT DISTINCT event_ticker FROM pull_plan WHERE status='planned' "
            f"AND event_ticker NOT LIKE '{FEED_EVENT_PREFIX}%'"
        )
    ]
    for event in events:
        tickers = [
            str(t)
            for (t,) in ledger.conn.execute(
                "SELECT DISTINCT ticker FROM market_snapshots WHERE event_ticker=?", (event,)
            )
        ]
        if tickers and not event_teams_mapped(event, tickers):
            changed += ledger.conn.execute(
                "UPDATE pull_plan SET status='superseded',note='unmapped_teams' "
                "WHERE status='planned' AND event_ticker=?",
                (event,),
            ).rowcount
    return changed


def retime_planned(ledger: Ledger, now: datetime) -> int:
    """Keep still-planned per-event rows on the resolved kickoff.

    A row whose event kickoff moved is shifted by the same amount through `_upsert`; a
    row whose kickoff moved into the past is `superseded` ('kickoff_passed') and can
    never fund a pull. An NCAAF close planned from a Kalshi estimate is superseded too.
    Returns rows changed.
    """
    now = _utc(now)
    changed = supersede_unevaluable(ledger)
    rows = ledger.conn.execute(
        "SELECT id,event_ticker,feed,target,kickoff,target_at,window_start,window_end,"
        "priority,source,entry,max_per_day FROM pull_plan WHERE status='planned' "
        f"AND event_ticker NOT LIKE '{FEED_EVENT_PREFIX}%'"
    ).fetchall()
    for (
        row_id, event, feed, target, stored, target_at, start, end, priority, source, entry, cap
    ) in rows:  # fmt: skip
        found = kickoffs.resolve(ledger.conn, str(event))
        if found is None:
            continue
        kickoff = found[0]
        delta = kickoff - _utc(str(stored))
        moved = abs(delta) > timedelta(seconds=60)
        if moved and kickoff <= now:
            ledger.conn.execute(
                "UPDATE pull_plan SET status='superseded',note='kickoff_passed' WHERE id=?",
                (row_id,),
            )
            changed += 1
            continue
        if target == "T-10m" and not _close_allowed(ledger.conn, str(event), str(feed)):
            ledger.conn.execute(
                "UPDATE pull_plan SET status='superseded',note='no_odds_kickoff' WHERE id=?",
                (row_id,),
            )
            changed += 1
            continue
        if not moved:
            continue
        changed += _upsert(
            ledger,
            event_ticker=str(event),
            feed=str(feed),
            target=str(target),
            kickoff=kickoff,
            target_at=_utc(str(target_at)) + delta,
            start=_utc(str(start)) + delta,
            end=_utc(str(end)) + delta,
            priority=int(priority),
            source=str(source),
            entry=None if entry is None else str(entry),
            max_per_day=None if cap is None else int(cap),
            now=now,
        )
    ledger.conn.commit()
    return changed


def plan_pulls(
    ledger: Ledger,
    kickoffs: Mapping[str, tuple[str, datetime]],
    now: datetime,
    calendar: ReleaseCalendar | None = None,
) -> int:
    """Upsert planned targets and close out expired ones. Returns rows planned.

    Without `calendar` this is Phase 3 exactly; with it, see `_plan_event_targets`.
    """
    if calendar is not None:
        stakes = stake_events(ledger.conn, now) if calendar.close_scope == "stake" else None
        planned = sum(
            _plan_event_targets(
                ledger, calendar, event, feed, _utc(kickoff), _utc(now), stakes=stakes
            )
            for event, (feed, kickoff) in kickoffs.items()
        )
        retime_planned(ledger, now)
        close_out(ledger, now)
        return planned
    now = _utc(now)
    stamp = now.isoformat()
    planned = 0
    for event_ticker, (feed, kickoff) in kickoffs.items():
        kickoff = _utc(kickoff)
        for name, offset, early, late, priority in TARGETS:
            target_at = kickoff - offset
            start, end = target_at - early, target_at + late
            if end < now:
                continue
            if name == "T-10m" and not _close_allowed(ledger.conn, event_ticker, feed):
                continue
            cursor = ledger.conn.execute(
                "INSERT INTO pull_plan (event_ticker,feed,target,kickoff,target_at,window_start,"
                "window_end,priority,status,credits,planned_at) "
                "VALUES (?,?,?,?,?,?,?,?,'planned',0,?) "
                "ON CONFLICT(event_ticker,target) DO UPDATE SET kickoff=excluded.kickoff,"
                "target_at=excluded.target_at,window_start=excluded.window_start,"
                "window_end=excluded.window_end WHERE pull_plan.status='planned' "
                "AND pull_plan.kickoff<>excluded.kickoff",
                (
                    event_ticker,
                    feed,
                    name,
                    kickoff.isoformat(),
                    target_at.isoformat(),
                    start.isoformat(),
                    end.isoformat(),
                    priority,
                    stamp,
                ),
            )
            planned += cursor.rowcount
    retime_planned(ledger, now)
    close_out(ledger, now)
    return planned


def close_out(ledger: Ledger, now: datetime) -> None:
    """Planned targets whose window ended: `skipped_budget` if they were due but
    unfunded, else `missed`."""
    ledger.conn.execute(
        "UPDATE pull_plan SET status=CASE WHEN budget_blocked_at IS NOT NULL "
        "THEN 'skipped_budget' ELSE 'missed' END WHERE status='planned' AND window_end<?",
        (_utc(now).isoformat(),),
    )
    ledger.conn.commit()


def _upsert(
    ledger: Ledger,
    *,
    event_ticker: str,
    feed: str,
    target: str,
    kickoff: datetime,
    target_at: datetime,
    start: datetime,
    end: datetime,
    priority: int,
    source: str,
    entry: str | None,
    max_per_day: int | None,
    now: datetime,
) -> int:
    """Insert a target, or refresh a still-planned one whose timing or priority changed."""
    cursor = ledger.conn.execute(
        "INSERT INTO pull_plan (event_ticker,feed,target,kickoff,target_at,window_start,"
        "window_end,priority,status,credits,planned_at,source,entry,max_per_day) "
        "VALUES (?,?,?,?,?,?,?,?,'planned',0,?,?,?,?) "
        "ON CONFLICT(event_ticker,target) DO UPDATE SET kickoff=excluded.kickoff,"
        "target_at=excluded.target_at,window_start=excluded.window_start,"
        "window_end=excluded.window_end,priority=excluded.priority,source=excluded.source,"
        "entry=excluded.entry,max_per_day=excluded.max_per_day "
        "WHERE pull_plan.status='planned' AND (pull_plan.kickoff<>excluded.kickoff "
        "OR pull_plan.window_start<>excluded.window_start "
        "OR pull_plan.window_end<>excluded.window_end "
        "OR pull_plan.priority<>excluded.priority OR pull_plan.source<>excluded.source)",
        (
            event_ticker,
            feed,
            target,
            kickoff.isoformat(),
            target_at.isoformat(),
            start.isoformat(),
            end.isoformat(),
            priority,
            now.isoformat(),
            source,
            entry,
            max_per_day,
        ),
    )
    return cursor.rowcount


def _plan_event_targets(
    ledger: Ledger,
    calendar: ReleaseCalendar,
    event_ticker: str,
    feed: str,
    kickoff: datetime,
    now: datetime,
    stakes: set[str] | None = None,
) -> int:
    """One event's targets under the release calendar.

    - T-10m sharp close on every feed (window kickoff -20m to -2m, as in Phase 3);
      with `stakes` (calendar `close_scope: stake`) only for events in it. A close
      dropped for that reason is `superseded` with note `no_stake`, and planned
      again if the event gains a stake before its window ends.
    - Feeds with calendar entries: each `kickoff` entry, window [target, target + 60m]
      cut at kickoff - 2m. Their T-24h/T-6h/T-90m are not planned.
    - Feeds without entries: Phase 3's T-24h/T-6h/T-90m at `default_priority`.
    Still-planned rows of the event that no longer match are marked `superseded`.
    """

    rows: list[tuple[str, datetime, datetime, datetime, int, str, str | None, int | None]] = []
    for name, offset, early, late, _priority in TARGETS:
        target_at = kickoff - offset
        if name == "T-10m":
            if not _close_allowed(ledger.conn, event_ticker, feed):
                continue
            if stakes is not None and event_ticker not in stakes:
                ledger.conn.execute(
                    "UPDATE pull_plan SET status='superseded',note='no_stake' "
                    "WHERE event_ticker=? AND target='T-10m' AND status='planned'",
                    (event_ticker,),
                )
                continue
            if stakes is not None:
                ledger.conn.execute(
                    "UPDATE pull_plan SET status='planned',note=NULL WHERE event_ticker=? "
                    "AND target='T-10m' AND status='superseded' AND note='no_stake' "
                    "AND window_end>=?",
                    (event_ticker, now.isoformat()),
                )
            rows.append(
                (
                    name,
                    target_at,
                    target_at - early,
                    target_at + late,
                    plan_priority(calendar.close_priority),
                    "close",
                    "close",
                    None,
                )
            )
        elif not calendar.has_entries(feed):
            rows.append(
                (
                    name,
                    target_at,
                    target_at - early,
                    target_at + late,
                    plan_priority(calendar.default_priority),
                    "default",
                    f"default:{name}",
                    None,
                )
            )
    for entry in calendar.kickoff_entries(feed):
        target_at = kickoff - timedelta(minutes=entry.minutes_before)
        end = min(target_at + RELEASE_WINDOW, kickoff - CLOSE_MIN_LEAD)
        rows.append(
            (
                entry.target,
                target_at,
                target_at,
                end,
                plan_priority(entry.priority),
                "kickoff",
                entry.key,
                entry.max_per_day,
            )
        )
    planned = 0
    for name, target_at, start, end, priority, source, entry_key, cap in rows:
        if end < now:
            continue
        planned += _upsert(
            ledger,
            event_ticker=event_ticker,
            feed=feed,
            target=name,
            kickoff=kickoff,
            target_at=target_at,
            start=start,
            end=end,
            priority=priority,
            source=source,
            entry=entry_key,
            max_per_day=cap,
            now=now,
        )
    wanted = [name for name, *_rest in rows]
    ledger.conn.execute(
        "UPDATE pull_plan SET status='superseded',note=COALESCE(note,'calendar') "
        f"WHERE event_ticker=? AND status='planned' AND target NOT IN "
        f"({','.join('?' * len(wanted))})",
        (event_ticker, *wanted),
    )
    return planned


def plan_feed_targets(
    ledger: Ledger,
    calendar: ReleaseCalendar,
    feeds: Iterable[str],
    now: datetime,
    grid: bool = False,
) -> int:
    """Feed-level targets for the next 48h: `clock` entries, and with `grid` one 15:00
    local target per eligible feed on a local day with no other target.

    A clock target is planned only while the feed has a known game kicking off within
    the entry's `requires_game_within_hours` after it. Feed-level rows store the next
    such kickoff so the free /events check has a window to look at.
    """

    now = _utc(now)
    feeds = sorted({feed for feed in feeds if evaluable_feed(feed)})
    games: dict[str, list[datetime]] = {}
    for _event, (feed, kickoff) in plan_kickoffs(ledger.conn, feeds, now, GAME_LOOKAHEAD).items():
        games.setdefault(feed, []).append(kickoff)
    for starts in games.values():
        starts.sort()
    planned = 0
    for feed in feeds:
        starts = games.get(feed, [])
        for target in calendar.clock_targets(feed, now - RELEASE_WINDOW, now + CALENDAR_HORIZON):
            reach = timedelta(hours=target.entry.requires_game_within_hours)
            upcoming = [k for k in starts if target.target_at < k <= target.target_at + reach]
            if not upcoming:
                continue
            planned += _upsert(
                ledger,
                event_ticker=f"{FEED_EVENT_PREFIX}{feed}",
                feed=feed,
                target=target.name,
                kickoff=upcoming[0],
                target_at=target.target_at,
                start=target.target_at,
                end=target.target_at + RELEASE_WINDOW,
                priority=plan_priority(target.entry.priority),
                source="release",
                entry=target.entry.key,
                max_per_day=target.entry.max_per_day,
                now=now,
            )
    if grid:
        planned += _plan_grid(ledger, calendar, feeds, games, now)
    ledger.conn.commit()
    return planned


def _plan_grid(
    ledger: Ledger,
    calendar: ReleaseCalendar,
    feeds: list[str],
    games: Mapping[str, list[datetime]],
    now: datetime,
) -> int:

    planned = 0
    today = calendar.local_date(now)
    for day in (today, today + timedelta(days=1)):
        at = calendar.grid_at(day)
        if at + RELEASE_WINDOW < now:
            continue
        day_start = calendar.local_at(day, time(0))
        day_end = calendar.local_at(day + timedelta(days=1), time(0))
        for feed in feeds:
            other = ledger.conn.execute(
                "SELECT 1 FROM pull_plan WHERE feed=? AND source<>'grid' "
                "AND status<>'superseded' AND target_at>=? AND target_at<? LIMIT 1",
                (feed, day_start.isoformat(), day_end.isoformat()),
            ).fetchone()
            name = f"G-{day.isoformat()}"
            event = f"{FEED_EVENT_PREFIX}{feed}"
            if other is not None:
                ledger.conn.execute(
                    "UPDATE pull_plan SET status='superseded',note=COALESCE(note,'grid') "
                    "WHERE event_ticker=? AND target=? AND status='planned'",
                    (event, name),
                )
                continue
            later = [k for k in games.get(feed, []) if k > at]
            planned += _upsert(
                ledger,
                event_ticker=event,
                feed=feed,
                target=name,
                kickoff=later[0] if later else at,
                target_at=at,
                start=at,
                end=at + RELEASE_WINDOW,
                priority=plan_priority(calendar.grid_priority),
                source="grid",
                entry="grid",
                max_per_day=None,
                now=now,
            )
    return planned


def merge_near_targets(ledger: Ledger, now: datetime) -> int:
    """Merge same-feed targets within 20 minutes into the higher-priority one.

    Recomputed on every rebuild over planned rows (plus recently pulled ones, which
    are fixed). The T-10m close never merges: its window is the sharp-close window.
    A merged row is not funded on its own; when its survivor is pulled it is marked
    pulled with it and shares the credit. Returns the number of merged rows.
    """
    now = _utc(now)
    ledger.conn.execute(
        "UPDATE pull_plan SET merged_into=NULL WHERE status='planned' AND merged_into IS NOT NULL"
    )
    # Only a row a pull really paid for or rode along with can absorb others (credits
    # 2.6a); a row that was itself absorbed (credits 0, note 'merged:') never chains.
    rows = ledger.conn.execute(
        "SELECT id,feed,priority,target_at,status,pulled_at FROM pull_plan "
        "WHERE source<>'close' AND ((status='planned' AND window_end>=?) "
        f"OR (status='pulled' AND pulled_at>=? AND {_REALLY_PULLED})) "
        "ORDER BY feed,CASE status WHEN 'pulled' THEN 0 ELSE 1 END,priority,target_at,id",
        (now.isoformat(), (now - RELEASE_WINDOW).isoformat()),
    ).fetchall()
    survivors: dict[str, list[tuple[int, datetime, datetime | None]]] = {}
    merges: list[tuple[int, int]] = []
    for row_id, feed, _priority, target_at, status, pulled_at in rows:
        at = _utc(str(target_at))
        near = [
            (abs((at - other).total_seconds()), sid)
            for sid, other, pulled in survivors.get(str(feed), [])
            if abs(at - other) <= MERGE_WINDOW
            # A pull made before a target's time cannot satisfy it.
            and (pulled is None or at <= pulled)
        ]
        if near and status == "planned":
            merges.append((min(near)[1], int(row_id)))
        else:
            pulled_time = _utc(str(pulled_at)) if status == "pulled" and pulled_at else None
            survivors.setdefault(str(feed), []).append((int(row_id), at, pulled_time))
    if merges:
        ledger.conn.executemany("UPDATE pull_plan SET merged_into=? WHERE id=?", merges)
    _absorb_merged_into_pulled(ledger)
    ledger.conn.commit()
    return len(merges)


# A pull_plan row a pull really satisfied: it was paid, or rode along a paid pull.
_REALLY_PULLED = "(credits>0 OR COALESCE(note,'') LIKE 'rode_along%')"


def _absorb_merged_into_pulled(ledger: Ledger) -> None:
    """Rows merged into a survivor that is already pulled count as pulled by it, when
    that survivor was really pulled and the pull came at or after the row's time."""
    ledger.conn.execute(
        "UPDATE pull_plan SET status='pulled',credits=0,"
        "pulled_at=(SELECT s.pulled_at FROM pull_plan s WHERE s.id=pull_plan.merged_into),"
        "note=COALESCE(note,'merged:'||merged_into) "
        "WHERE status='planned' AND EXISTS (SELECT 1 FROM pull_plan s "
        "WHERE s.id=pull_plan.merged_into AND s.status='pulled' "
        "AND (s.credits>0 OR COALESCE(s.note,'') LIKE 'rode_along%') "
        "AND s.pulled_at>=pull_plan.target_at)"
    )


def _day_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def _days_left_in_month(today: date) -> int:
    nxt = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    return (nxt - today).days


def plan_daily_cap(ledger: Ledger, settings: Settings, now: datetime) -> int:
    """Credits plan pulls may spend today: (1 - odds_entry_share) of the day's budget.

    The day's budget is the cadence planner's figure for today when recorded, else the
    latest known month balance spread over the days left (with the 5% reserve).
    """
    now = _utc(now)
    day = ledger.cadence_day(now.date())
    budget = float(day["budget"]) if day and day.get("budget") else 0.0  # type: ignore[arg-type]
    if budget <= 0:
        row = ledger.conn.execute(
            "SELECT odds_remaining FROM runs WHERE odds_remaining IS NOT NULL "
            "ORDER BY ran_at DESC,id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            budget = float(row[0]) * RESERVE_FRACTION / max(1, _days_left_in_month(now.date()))
    share = (
        1.0
        if settings.odds_grid == "fallback"
        else min(1.0, max(0.0, 1.0 - settings.odds_entry_share))
    )
    return max(0, math.floor(budget * share + 1e-9))


def plan_credits_today(ledger: Ledger, now: datetime) -> float:
    start, end = _day_bounds(_utc(now))
    row = ledger.conn.execute(
        "SELECT COALESCE(SUM(credits),0) FROM pull_plan WHERE pulled_at>=? AND pulled_at<?",
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    return float(row[0])


def _due_rows(
    ledger: Ledger, now: datetime, feed: str | None = None, include_merged: bool = False
) -> list[tuple[int, str, int, str]]:
    stamp = _utc(now).isoformat()
    sql = (
        "SELECT id,feed,priority,window_end FROM pull_plan WHERE status='planned' "
        "AND window_start<=? AND window_end>=?"
        + ("" if include_merged else " AND merged_into IS NULL")
    )
    params: tuple[str, ...] = (stamp, stamp)
    if feed is not None:
        sql += " AND feed=?"
        params = (*params, feed)
    return [
        (int(r[0]), str(r[1]), int(r[2]), str(r[3]))
        for r in ledger.conn.execute(sql + " ORDER BY id", params)
    ]


def _groups_ahead(ledger: Ledger, now: datetime, priority: int) -> int:
    """Distinct (feed, 30-min bucket) pulls of higher-priority targets still ahead today."""
    now = _utc(now)
    _start, end = _day_bounds(now)
    buckets: set[tuple[str, int]] = set()
    for feed, window_start in ledger.conn.execute(
        "SELECT feed,window_start FROM pull_plan WHERE status='planned' AND priority<? "
        "AND merged_into IS NULL AND window_start>? AND window_start<?",
        (priority, now.isoformat(), end.isoformat()),
    ):
        at = _utc(str(window_start))
        buckets.add((str(feed), int(at.timestamp() // GROUP_BUCKET.total_seconds())))
    return len(buckets)


def month_credits_left(ledger: Ledger, now: datetime) -> int | None:
    """The latest Odds API balance a run recorded this UTC month, if any."""
    now = _utc(now)
    month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    row = ledger.conn.execute(
        "SELECT odds_remaining FROM runs WHERE odds_remaining IS NOT NULL AND ran_at>=? "
        "ORDER BY ran_at DESC,id DESC LIMIT 1",
        (month_start.isoformat(),),
    ).fetchone()
    return int(row[0]) if row is not None else None


PLAN_BORROW_DAYS = 2


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


def month_start_balance(ledger: Ledger, now: datetime) -> int | None:
    """The highest Odds API balance a run recorded this UTC month (its first run)."""
    start, _end = _month_bounds(_utc(now))
    row = ledger.conn.execute(
        "SELECT MAX(odds_remaining) FROM runs WHERE odds_remaining IS NOT NULL AND ran_at>=?",
        (start.isoformat(),),
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else None


def plan_share(settings: Settings) -> float:
    """The plan's share of the month: everything under ODDS_GRID=fallback, else what
    the rotation does not keep."""
    if settings.odds_grid == "fallback":
        return 1.0
    return min(1.0, max(0.0, 1.0 - settings.odds_entry_share))


def _allowance_window(
    ledger: Ledger, settings: Settings, now: datetime
) -> tuple[datetime, datetime, int | None]:
    """(start, end, usable credits) the plan's allowance accrues over.

    Normally the UTC month, with usable = month-start balance less the hard and move
    reserves. `plan_allowance_since` (a date inside this month) restarts it from that
    day: usable = the balance on that day less the hard reserve and the move reserve
    unused on that day, and only plan credits spent from then on count. Used when the
    plan's share changes mid-month, so the new share is not applied retroactively.
    """
    now = _utc(now)
    start, end = _month_bounds(now)
    since = settings.plan_allowance_since
    if since is not None and start.date() < since <= now.date():
        epoch = datetime(since.year, since.month, since.day, tzinfo=timezone.utc)
        row = ledger.conn.execute(
            "SELECT MAX(odds_remaining) FROM runs WHERE odds_remaining IS NOT NULL "
            "AND ran_at>=? AND ran_at<?",
            (epoch.isoformat(), end.isoformat()),
        ).fetchone()
        balance = int(row[0]) if row is not None and row[0] is not None else None
        # The move reserve unused on the restart date, not now: otherwise `usable`
        # (and the allowance) grows as move pulls use the reserve (credits 2.6c).
        used = ledger.conn.execute(
            "SELECT COUNT(*) FROM odds_triggers WHERE status='pulled' "
            "AND created_at>=? AND created_at<?",
            (start.isoformat(), epoch.isoformat()),
        ).fetchone()[0]
        reserve = max(0, settings.odds_move_reserve - int(used))
        if balance is not None:
            return epoch, end, max(0, balance - PLAN_HARD_RESERVE - reserve)
    balance = month_start_balance(ledger, now)
    if balance is None:
        return start, end, None
    usable = max(0, balance - PLAN_HARD_RESERVE - max(0, settings.odds_move_reserve))
    return start, end, usable


def plan_allowance(ledger: Ledger, settings: Settings, now: datetime) -> float | None:
    """Phase 3-E month-to-date plan allowance, or None before any balance is recorded.

    The plan may spend `plan_share` of the usable credits (see `_allowance_window`),
    accrued evenly by UTC day with `PLAN_BORROW_DAYS` days borrowed ahead. Quiet days
    bank credit for busy ones (an NFL Sunday), and over the window the plan can
    never take the rotation's share.
    """
    now = _utc(now)
    start, end, usable = _allowance_window(ledger, settings, now)
    if usable is None:
        return None
    days = (end - start).days
    elapsed = (now.date() - start.date()).days + 1
    accrued = min(1.0, (elapsed + PLAN_BORROW_DAYS) / days)
    return plan_share(settings) * usable * accrued


def plan_credits_between(ledger: Ledger, start: datetime, end: datetime) -> float:
    """Credits charged to the plan's allowance: plan pulls, plus one per measurement
    pull (credits 2.4: measurement pulls are paid from the plan's share).

    T-10m closes are not charged: they are funded outside the allowance (see
    `select_plan_pull`). A pull shared with other targets charges only their share.
    """
    row = ledger.conn.execute(
        "SELECT COALESCE(SUM(credits),0) FROM pull_plan WHERE pulled_at>=? AND pulled_at<? "
        f"AND target<>'{CLOSE_TARGET}'",
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    measured = ledger.conn.execute(
        "SELECT COUNT(*) FROM measure_pulls WHERE created_at>=? AND created_at<?",
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    return float(row[0]) + float(measured[0])


def plan_credits_month(ledger: Ledger, now: datetime) -> float:
    start, end = _month_bounds(_utc(now))
    row = ledger.conn.execute(
        "SELECT COALESCE(SUM(credits),0) FROM pull_plan WHERE pulled_at>=? AND pulled_at<?",
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    return float(row[0])


def plan_allowance_left(ledger: Ledger, settings: Settings, now: datetime) -> float | None:
    allowance = plan_allowance(ledger, settings, now)
    if allowance is None:
        return None
    start, end, _usable = _allowance_window(ledger, settings, now)
    return allowance - plan_credits_between(ledger, start, end)


# The rotation holds credits for the month's last top-priority pulls only in the
# final days of the month. Holding the whole known demand all month (~50 credits on
# the live 12-feed schedule) cut the 72h+ rotation's budget by about a third.
PLAN_HOLD_WINDOW = timedelta(days=7)


def plan_hold(ledger: Ledger, settings: Settings, calendar: ReleaseCalendar, now: datetime) -> int:
    """Credits the rotation leaves above the plan floor (Phase 3-E).

    Zero until the last `PLAN_HOLD_WINDOW` of the month; then the known top-priority
    demand to month end. The T-10m closes in it are held in full (they are funded
    outside the plan allowance); the other top-priority pulls only up to what the plan
    may still spend this month.
    """
    now = _utc(now)
    _start, end = _month_bounds(now)
    if end - now > PLAN_HOLD_WINDOW:
        return 0
    until = min(now + GAME_LOOKAHEAD, end)
    demand = must_demand(ledger, calendar, now, until)
    closes = must_demand(ledger, calendar, now, until, closes_only=True)
    start, end, usable = _allowance_window(ledger, settings, now)
    if usable is None:
        return demand
    unspent = plan_share(settings) * usable - plan_credits_between(ledger, start, end)
    return closes + max(0, min(demand - closes, math.floor(unspent + 1e-9)))


def move_reserve_left(ledger: Ledger, settings: Settings, now: datetime) -> int:
    """Credits still held back this month for move-trigger pulls."""
    return max(0, settings.odds_move_reserve - ledger.odds_triggers_pulled_in_month(now))


def plan_floor(ledger: Ledger, settings: Settings, now: datetime) -> int:
    """Plan pulls stop when the month's balance would drop below this."""
    return PLAN_HARD_RESERVE + move_reserve_left(ledger, settings, now)


def _entry_pulls_today(
    ledger: Ledger, calendar: ReleaseCalendar, feed: str, entry: str, now: datetime
) -> int:
    day = calendar.local_date(now)
    start = calendar.local_at(day, time(0))
    end = calendar.local_at(day + timedelta(days=1), time(0))
    row = ledger.conn.execute(
        "SELECT COUNT(DISTINCT pulled_at) FROM pull_plan WHERE feed=? AND entry=? "
        "AND status='pulled' AND credits>0 AND pulled_at>=? AND pulled_at<?",
        (feed, entry, start.isoformat(), end.isoformat()),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def soccer_feeds_allowed(
    ledger: Ledger, calendar: ReleaseCalendar, now: datetime
) -> set[str] | None:
    """On a local Saturday/Sunday, the soccer feeds the plan may fund (None = no cap).

    The cap keeps the feeds with the most games kicking off that local day (ties by
    feed name); feeds already funded today stay allowed.
    """
    cap = calendar.soccer_weekend_feed_cap
    day = calendar.local_date(now)
    if cap <= 0 or day.weekday() < 5:
        return None
    start = calendar.local_at(day, time(0))
    end = calendar.local_at(day + timedelta(days=1), time(0))
    funded = {
        str(feed)
        for (feed,) in ledger.conn.execute(
            "SELECT DISTINCT feed FROM pull_plan WHERE feed LIKE 'soccer_%' AND credits>0 "
            "AND pulled_at>=? AND pulled_at<?",
            (start.isoformat(), end.isoformat()),
        )
    }
    counts = [
        (-int(n), str(feed))
        for feed, n in ledger.conn.execute(
            "SELECT feed,COUNT(DISTINCT event_ticker) FROM pull_plan WHERE feed LIKE 'soccer_%' "
            "AND event_ticker NOT LIKE 'feed:%' AND kickoff>=? AND kickoff<? GROUP BY feed",
            (start.isoformat(), end.isoformat()),
        )
    ]
    ranked = [feed for _n, feed in sorted(counts)]
    allowed = set(funded)
    for feed in ranked:
        if len(allowed) >= cap:
            break
        allowed.add(feed)
    return allowed


def select_plan_pull(
    ledger: Ledger,
    settings: Settings,
    now: datetime,
    exclude: Iterable[str] = (),
    calendar: ReleaseCalendar | None = None,
) -> PlanPick | None:
    """The funded feed to pull now for its due targets, or None.

    T-10m closes are funded outside the plan allowance, down to the plan floor; other
    targets need allowance left. Due targets that cannot be funded are stamped
    `budget_blocked_at`, so if they
    expire unpulled they are recorded as `skipped_budget` rather than `missed`. Due
    targets of another feed that were fundable but lost to this tick's pick get the
    note `deferred_other_feed` and no budget stamp.
    With `calendar`, a row past its entry's `max_per_day` and soccer feeds over the
    weekend cap are held back too, with the reason in `note`. Plan pulls never spend
    the month's last `plan_floor` credits (hard reserve plus move reserve).
    """
    if settings.odds_pull_plan == "off":
        return None
    now = _utc(now)
    excluded = set(exclude)
    by_feed: dict[str, list[tuple[int, int, str]]] = {}
    for row_id, feed, priority, window_end in _due_rows(ledger, now):
        if feed not in excluded:
            by_feed.setdefault(feed, []).append((row_id, priority, window_end))
    if not by_feed:
        return None
    held: dict[int, str] = {}
    if calendar is not None:
        allowed = soccer_feeds_allowed(ledger, calendar, now)
        for feed, rows in list(by_feed.items()):
            if allowed is not None and feed.startswith("soccer_") and feed not in allowed:
                held.update({i: "soccer_weekend_cap" for i, _p, _e in rows})
                del by_feed[feed]
                continue
            keep = []
            for row_id, priority, window_end in rows:
                entry, cap = ledger.conn.execute(
                    "SELECT entry,max_per_day FROM pull_plan WHERE id=?", (row_id,)
                ).fetchone()
                if cap is not None and _entry_pulls_today(
                    ledger, calendar, feed, str(entry), now
                ) >= int(cap):
                    held[row_id] = "max_per_day"
                else:
                    keep.append((row_id, priority, window_end))
            if keep:
                by_feed[feed] = keep
            else:
                del by_feed[feed]
    allowance_left = plan_allowance_left(ledger, settings, now) if calendar is not None else None
    remaining = (
        math.floor(allowance_left + 1e-9)
        if allowance_left is not None
        else plan_daily_cap(ledger, settings, now) - plan_credits_today(ledger, now)
    )
    left = month_credits_left(ledger, now)
    floor = plan_floor(ledger, settings, now)
    floor_ok = left is None or left - 1 >= floor
    if not floor_ok:
        remaining = 0
    # Under the calendar, pulls below the top priority also leave one credit per
    # top-priority pull still ahead in the known schedule (`must_demand`), so the
    # month's last closes and NFL clocks are funded.
    top = plan_priority(5)
    low_blocked = (
        calendar is not None
        and left is not None
        and floor_ok
        and left - 1 < floor + must_demand(ledger, calendar, now)
    )

    ordered = sorted(
        by_feed.items(),
        key=lambda item: (min(p for _i, p, _e in item[1]), min(e for _i, _p, e in item[1])),
    )
    closes = {
        int(r[0])
        for r in ledger.conn.execute(
            f"SELECT id FROM pull_plan WHERE status='planned' AND target='{CLOSE_TARGET}'"
        )
    }
    blocked: list[int] = []
    deferred: list[int] = []
    pick: PlanPick | None = None
    for feed, rows in ordered:
        priority = min(p for _i, p, _e in rows)
        # A due T-10m close is funded outside the plan allowance: it only needs the
        # month to stay above the plan floor (hard reserve plus unused move reserve).
        has_close = any(i in closes for i, _p, _e in rows)
        fundable = not (low_blocked and priority > top) and (
            remaining - _groups_ahead(ledger, now, priority) >= 1 or (has_close and floor_ok)
        )
        if fundable and pick is not None:
            # Lost only to the feed picked this tick: not a budget block (credits
            # 2.6b). The workflow asks `pull-due` again once that pull is recorded.
            deferred.extend(i for i, _p, _e in rows)
        elif fundable:
            primary = min(rows, key=lambda r: (r[1], r[2], r[0]))[0]
            source_row = ledger.conn.execute(
                "SELECT source FROM pull_plan WHERE id=?", (primary,)
            ).fetchone()
            pick = PlanPick(
                feed,
                tuple(i for i, _p, _e in rows),
                priority,
                primary_id=primary,
                source=str(source_row[0]) if source_row and source_row[0] else None,
            )
        else:
            blocked.extend(i for i, _p, _e in rows)
    blocked.extend(held)
    if deferred:
        ledger.conn.executemany(
            "UPDATE pull_plan SET note=COALESCE(note,'deferred_other_feed') WHERE id=?",
            [(row_id,) for row_id in deferred],
        )
        ledger.conn.commit()
    if blocked:
        # Rows merged into a blocked survivor are blocked with it.
        merged = [
            int(r[0])
            for r in ledger.conn.execute(
                "SELECT id FROM pull_plan WHERE status='planned' AND merged_into IN "
                f"({','.join('?' * len(blocked))})",
                blocked,
            )
        ]
        ledger.conn.executemany(
            "UPDATE pull_plan SET budget_blocked_at=COALESCE(budget_blocked_at,?),"
            "note=COALESCE(note,?) WHERE id=?",
            [(now.isoformat(), held.get(row_id), row_id) for row_id in [*blocked, *merged]],
        )
        ledger.conn.commit()
    return pick


def primary_target(ledger: Ledger, feed: str, now: datetime) -> tuple[int, str] | None:
    """(id, source) of the due row a pull of `feed` now is attributed to."""
    rows = _due_rows(ledger, now, feed)
    if not rows:
        return None
    row_id = min(rows, key=lambda r: (r[2], r[3], r[0]))[0]
    source = ledger.conn.execute("SELECT source FROM pull_plan WHERE id=?", (row_id,)).fetchone()
    return row_id, str(source[0]) if source and source[0] else "default"


def mark_pulled(
    ledger: Ledger, feed: str, now: datetime, credits: float, paid_by: str | None = None
) -> int:
    """Mark the feed's due targets pulled, sharing `credits` across them.

    `credits` is 1 for a plan-funded pull and 0 when the targets rode along on a pull
    made for another reason (rotation, trigger, measurement), named by `paid_by`.
    Rows merged into a pulled row are pulled with it.
    """
    return len(mark_pulled_ids(ledger, feed, now, credits, paid_by))


def mark_pulled_ids(
    ledger: Ledger, feed: str, now: datetime, credits: float, paid_by: str | None = None
) -> list[int]:
    rows = [row_id for row_id, *_ in _due_rows(ledger, now, feed, include_merged=True)]
    if not rows:
        return []
    merged = [
        int(r[0])
        for r in ledger.conn.execute(
            "SELECT id FROM pull_plan WHERE status='planned' AND merged_into IN "
            f"({','.join('?' * len(rows))})",
            rows,
        )
        if int(r[0]) not in rows
    ]
    ids = [*rows, *merged]
    share = credits / len(ids)
    note = f"rode_along:{paid_by}" if credits == 0 and paid_by else None
    ledger.conn.executemany(
        "UPDATE pull_plan SET status='pulled',pulled_at=?,credits=?,note=COALESCE(note,?) "
        "WHERE id=?",
        [(_utc(now).isoformat(), share, note, row_id) for row_id in ids],
    )
    ledger.conn.commit()
    return ids


def record_pull_outcome(
    ledger: Ledger, row_ids: Iterable[int], candidates: int | None, gate_candidates: int | None
) -> None:
    """Copy the pull's candidate counts (from `feed_pulls`) onto the rows it satisfied."""
    ledger.conn.executemany(
        "UPDATE pull_plan SET candidates=?,gate_candidates=? WHERE id=?",
        [(candidates, gate_candidates, row_id) for row_id in row_ids],
    )
    ledger.conn.commit()


# Why a pull of a feed ran: a plan row's source (close, kickoff, release, default, grid)
# when the plan paid for it, else the reason the run pulled it.
PULL_SOURCES = ("close", "kickoff", "release", "default", "grid", "move", "measure", "rotation")
_TAGGED_TABLES = ("signals", "fills", "shadow_decisions")


def tag_pull_rows(
    ledger: Ledger,
    feed: str,
    since: datetime,
    source: str,
    pull_plan_id: int | None,
) -> tuple[int | None, int | None]:
    """Stamp `pull_source` / `pull_plan_id` on this cycle's rows for `feed`.

    Covers the feed's `feed_pulls` row and every `signals`, `fills` and
    `shadow_decisions` row written since `since` for that feed's Kalshi series. Only
    rows not yet tagged are touched, so a row is written once and never re-tagged.
    Returns the pull's (candidates, gate_candidates) from `feed_pulls`.
    """
    stamp = _utc(since).isoformat()
    prefixes = [series for series, sport in KALSHI_SERIES_TO_SPORT.items() if sport == feed]
    ledger.conn.execute(
        "UPDATE feed_pulls SET pull_source=?,pull_plan_id=? "
        "WHERE feed=? AND created_at>=? AND pull_source IS NULL",
        (source, pull_plan_id, feed, stamp),
    )
    if prefixes:
        like = " OR ".join("ticker LIKE ?" for _ in prefixes)
        patterns = [f"{series}-%" for series in prefixes]
        for table in _TAGGED_TABLES:
            ledger.conn.execute(
                f"UPDATE {table} SET pull_source=?,pull_plan_id=? "
                f"WHERE created_at>=? AND pull_source IS NULL AND ({like})",
                (source, pull_plan_id, stamp, *patterns),
            )
    row = ledger.conn.execute(
        "SELECT candidates,gate_candidates FROM feed_pulls WHERE feed=? AND created_at>=? "
        "ORDER BY id DESC LIMIT 1",
        (feed, stamp),
    ).fetchone()
    ledger.conn.commit()
    if row is None:
        return None, None
    return (
        int(row[0]) if row[0] is not None else None,
        int(row[1]) if row[1] is not None else None,
    )


def must_demand(
    ledger: Ledger,
    calendar: ReleaseCalendar,
    now: datetime,
    until: datetime | None = None,
    closes_only: bool = False,
) -> int:
    """Top-priority plan pulls still ahead in the known schedule (Phase 3-E).

    One per (feed, 30-min bucket) of every known game's T-10m close and of every
    brief-priority-5 clock target with a qualifying game, from now to `until` (default
    `GAME_LOOKAHEAD`; games after `until` still qualify a clock before it), minus
    buckets already pulled. The rotation and lower-priority plan pulls leave this
    many credits above the plan floor, so the month's last closes and NFL clocks are
    not starved by pulls that happened to run first. With `closes_only`, only the
    T-10m closes count.
    """
    now = _utc(now)
    until = _utc(until) if until is not None else now + GAME_LOOKAHEAD
    feeds = eligible_feeds(ledger.conn)
    bucket = GROUP_BUCKET.total_seconds()
    games: dict[str, list[datetime]] = {}
    demand: set[tuple[str, int]] = set()
    stakes = stake_events(ledger.conn, now) if calendar.close_scope == "stake" else None
    for event, (feed, kickoff) in plan_kickoffs(ledger.conn, feeds, now, GAME_LOOKAHEAD).items():
        games.setdefault(feed, []).append(kickoff)
        if stakes is not None and event not in stakes:
            continue
        close = kickoff - timedelta(minutes=10)
        if close + timedelta(minutes=8) >= now and close - timedelta(minutes=10) < until:
            demand.add((feed, int((close - timedelta(minutes=10)).timestamp() // bucket)))
    for feed in [] if closes_only else feeds:
        kickoffs = games.get(feed, [])
        for target in calendar.clock_targets(feed, now - RELEASE_WINDOW, until):
            if target.entry.priority < 5 or target.target_at + RELEASE_WINDOW < now:
                continue
            reach = timedelta(hours=target.entry.requires_game_within_hours)
            if any(target.target_at < k <= target.target_at + reach for k in kickoffs):
                demand.add((feed, int(target.target_at.timestamp() // bucket)))
    done = {
        (str(feed), int(_utc(str(start)).timestamp() // bucket))
        for feed, start in ledger.conn.execute(
            "SELECT feed,window_start FROM pull_plan WHERE status='pulled' AND window_end>=?",
            (now.isoformat(),),
        )
    }
    return len(demand - done)
