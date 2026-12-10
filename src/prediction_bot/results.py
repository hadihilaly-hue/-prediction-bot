"""Final results for every tracked market (`pbot results-sync`). Measurement only.

The bot stores a result in `settlements` only for markets it bought. The fake books
(`books_report`) grade every side the ledger ever looked at, so this module records the
final yes/no of every ticker found in closing_quotes, shadow_decisions, maker_shadow,
paper_orders or fills once its kickoff is more than `RESULT_DELAY` past.

Each run asks Kalshi with the call `Engine.settle_open_positions` uses
(`get_markets(status=None, tickers=[...])`, 50 tickers a call) for at most
`max_batches` batches. Newest games go first, then the older backlog, a little each run
until none is left. Outcomes of a lookup:

- settled yes/no: a row in `market_results` (never asked again);
- served but not settled yet: `market_result_checks.status='pending'`, asked again later
  (after every ticker never asked before);
- finalized without a yes/no result (voided): `status='void'`, never asked again;
- missing from Kalshi's answer `MISS_LIMIT` times: `status='unavailable'`, never again.

Nothing here touches cash, positions, orders or settlements.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from prediction_bot.venues.kalshi import KalshiClient

log = logging.getLogger(__name__)

BATCH = 50
RESULT_DELAY = timedelta(hours=4)
# A ticker with no known kickoff is asked about once its newest row is this old.
NO_KICKOFF_DELAY = timedelta(days=7)
MISS_LIMIT = 3
FINAL_STATUSES = frozenset({"settled", "finalized", "determined"})

# (table, kickoff expression, row-time column) per tracked table.
SOURCES: tuple[tuple[str, str, str], ...] = (
    ("closing_quotes", "NULLIF(commence_time,'')", "fetched_at"),
    ("shadow_decisions", "COALESCE(commence_time,commence_time_backfill)", "created_at"),
    ("maker_shadow", "commence_time", "created_at"),
    ("paper_orders", "commence_time", "created_at"),
    ("fills", "COALESCE(commence_time,commence_time_backfill)", "created_at"),
)


@dataclass
class SyncResult:
    candidates: int = 0
    batches: int = 0
    recorded: int = 0
    pending: int = 0
    void: int = 0
    unavailable: int = 0
    seeded: int = 0
    left: int = 0
    error: str | None = None
    tickers_recorded: list[str] = field(default_factory=list)


def _parse(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _present(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def tracked_kickoffs(conn: sqlite3.Connection) -> dict[str, tuple[datetime | None, datetime]]:
    """Every tracked ticker -> (latest known kickoff or None, newest row time)."""
    kickoff: dict[str, datetime | None] = {}
    newest: dict[str, datetime] = {}
    for table, expr, created in SOURCES:
        columns = _present(conn, table)
        if not columns:
            continue
        bare = expr.replace("NULLIF(", "").replace("COALESCE(", "").replace(")", "")
        names = [part for part in bare.split(",") if part and not part.startswith("'")]
        kick_sql = expr if all(n in columns for n in names) else "NULL"
        for ticker, raw_kick, raw_created in conn.execute(
            f"SELECT ticker,{kick_sql},{created} FROM {table}"
        ):
            t = str(ticker)
            k = _parse(raw_kick)
            c = _parse(raw_created)
            best = kickoff.get(t)
            kickoff[t] = k if k is not None and (best is None or k > best) else best
            if c is not None and (t not in newest or c > newest[t]):
                newest[t] = c
    # The event's latest known kickoff wins (rows keep the kickoff of decision time).
    try:
        events = {
            str(e): _parse(k)
            for e, k in conn.execute("SELECT event_ticker,kickoff FROM event_kickoffs")
        }
    except sqlite3.OperationalError:
        events = {}
    out: dict[str, tuple[datetime | None, datetime]] = {}
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for t, k in kickoff.items():
        event_kick = events.get(t.rsplit("-", 1)[0])
        out[t] = (event_kick or k, newest.get(t, epoch))
    return out


def seed_from_settlements(conn: sqlite3.Connection, now: datetime) -> int:
    """Copy the results the bot already settled (they came from the same Kalshi call)."""
    rows = conn.execute(
        "SELECT ticker,result FROM settlements WHERE result IN ('yes','no') "
        "AND ticker NOT IN (SELECT ticker FROM market_results)"
    ).fetchall()
    conn.executemany(
        "INSERT OR IGNORE INTO market_results (ticker,event_ticker,result,recorded_at) "
        "VALUES (?,?,?,?)",
        [(str(t), str(t).rsplit("-", 1)[0], str(r), now.isoformat()) for t, r in rows],
    )
    conn.commit()
    return len(rows)


def due_tickers(conn: sqlite3.Connection, now: datetime) -> list[str]:
    """Tickers to ask about, in order: never asked (newest kickoff first), then pending
    ones by oldest check. Skips known results and void/unavailable tickers."""
    known = {str(r[0]) for r in conn.execute("SELECT ticker FROM market_results")}
    checks = {
        str(t): (str(s), str(at))
        for t, s, at in conn.execute(
            "SELECT ticker,status,last_checked_at FROM market_result_checks"
        )
    }
    fresh: list[tuple[datetime, str]] = []
    retry: list[tuple[str, str]] = []
    for ticker, (kick, newest) in tracked_kickoffs(conn).items():
        if ticker in known:
            continue
        due = kick + RESULT_DELAY <= now if kick is not None else newest + NO_KICKOFF_DELAY <= now
        if not due:
            continue
        check = checks.get(ticker)
        if check is None:
            fresh.append((kick or newest, ticker))
        elif check[0] == "pending":
            retry.append((check[1], ticker))
    fresh.sort(key=lambda item: (item[0], item[1]), reverse=True)
    retry.sort()
    return [t for _, t in fresh] + [t for _, t in retry]


def _check(conn: sqlite3.Connection, ticker: str, status: str, now: datetime, miss: bool) -> None:
    conn.execute(
        "INSERT INTO market_result_checks (ticker,status,misses,last_checked_at) "
        "VALUES (?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET status=excluded.status,"
        "misses=market_result_checks.misses+?,last_checked_at=excluded.last_checked_at",
        (ticker, status, 1 if miss else 0, now.isoformat(), 1 if miss else 0),
    )


def sync_results(
    conn: sqlite3.Connection,
    kalshi: KalshiClient,
    *,
    max_batches: int,
    now: datetime | None = None,
) -> SyncResult:
    """One run of `pbot results-sync`. A Kalshi error stops the run; what was already
    looked up stays stored, and the error is returned in `SyncResult.error`."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    out = SyncResult()
    out.seeded = seed_from_settlements(conn, now)
    tickers = due_tickers(conn, now)
    out.candidates = len(tickers)
    done = 0
    for i in range(0, len(tickers), BATCH):
        if out.batches >= max_batches:
            break
        batch = tickers[i : i + BATCH]
        try:
            markets = kalshi.get_markets(status=None, tickers=batch)
        except Exception as exc:  # noqa: BLE001 - report and stop; never fail the cycle
            log.exception("results-sync: Kalshi lookup failed")
            out.error = f"{type(exc).__name__}: {exc}"
            break
        out.batches += 1
        served = {m.ticker: m for m in markets}
        for ticker in batch:
            m = served.get(ticker)
            if m is None:
                misses = conn.execute(
                    "SELECT misses FROM market_result_checks WHERE ticker=?", (ticker,)
                ).fetchone()
                gone = (0 if misses is None else int(misses[0])) + 1 >= MISS_LIMIT
                _check(conn, ticker, "unavailable" if gone else "pending", now, miss=True)
                out.unavailable += int(gone)
                out.pending += int(not gone)
            elif m.result in ("yes", "no"):
                conn.execute(
                    "INSERT OR IGNORE INTO market_results (ticker,event_ticker,result,recorded_at)"
                    " VALUES (?,?,?,?)",
                    (ticker, m.event_ticker or None, m.result, now.isoformat()),
                )
                conn.execute("DELETE FROM market_result_checks WHERE ticker=?", (ticker,))
                out.recorded += 1
                out.tickers_recorded.append(ticker)
            elif m.status in FINAL_STATUSES and m.result:
                _check(conn, ticker, "void", now, miss=False)
                out.void += 1
            else:
                _check(conn, ticker, "pending", now, miss=False)
                out.pending += 1
        conn.commit()
        done += len(batch)
    out.left = max(0, len(tickers) - done)
    return out


def results_map(conn: sqlite3.Connection) -> dict[str, str]:
    """ticker -> 'yes'/'no' from market_results, with the bot's own settlements as a
    fallback (a ledger that never ran results-sync still grades its fills)."""
    out: dict[str, str] = {}
    for table in ("settlements", "market_results"):
        try:
            rows: Iterable[tuple[object, object]] = conn.execute(
                f"SELECT ticker,result FROM {table} WHERE result IN ('yes','no')"
            )
            for ticker, result in rows:
                out[str(ticker)] = str(result)
        except sqlite3.OperationalError:
            continue
    return out


def format_sync(result: SyncResult) -> str:
    line = (
        f"results-sync: {result.recorded} results recorded from {result.batches} lookups; "
        f"{result.pending} not settled yet, {result.void} void, "
        f"{result.unavailable} marked unavailable; {result.seeded} copied from settlements; "
        f"{result.left} due tickers left for later runs"
    )
    if result.error:
        line += f"\nwarning: stopped early: {result.error}"
    return line
