"""Price paths for settled games (`pbot paths-sync`) and the books built on them.
Measurement only: nothing here places, sells or books anything.

After a market has a final result (`market_results`), Kalshi 1-minute candles are
fetched for tickers with a fill, a practice resting order filled under the queue model
(maker_shadow.fill_queue_at) or a v3 near miss with a clean close:

- in-game: kickoff to kickoff + `IN_GAME_HOURS` (the game is settled by then), for all;
- pre-game: the first fill to kickoff, for fills and practice-order fills.

Kalshi serves at most 5,000 candles a call, so windows are paged in `PAGE_MINUTES`
chunks; `max_calls` caps the calls per run (a ticker is only started when all its calls
fit). Raw candles are not stored. Per phase, `price_paths` keeps one `mark` row per
clock-aligned 5 minutes (yes bid and ask at the mark, carried forward from the last
candle at or before it; an empty side, which Kalshi reports as bid 0 / ask 1, is stored
as no quote; and the traded high/low inside those 5 minutes), plus one
`max_bid` and one `min_ask` row with their times. `price_path_fetches` records what was
fetched, so nothing is fetched twice; the daily archive moves old `price_paths` rows out
like other snapshots (`pbot ledger-archive-fetch` brings them back for analysis).

Books (all cents per contract, game-clustered 95% intervals, clv-report verdict rule):
- In-game replay: each real fill, and both sides of each tracked market entered at the
  kickoff mid, held to the end vs sold at the first in-game 5-minute mark whose bid
  reaches 2x entry, entry + 10c, entry + 20c, or (stop) falls to half the entry or
  lower. Sales pay the taker fee at the sale price; the mid entry pays the taker fee.
- In-game calibration: every in-game 5-minute mid against the result, by 10c band.
- Resting exit: each practice resting order with a fill, with a sell parked at entry
  +1c, +2c, +3c from the fill until the kickoff buffer. It fills only when a later
  pre-game 5-minute window traded strictly through it (trade_through_fill mirrored for
  a sell, at 5-minute resolution: only windows starting at or after the fill count);
  otherwise it is sold at the T-5 bid. A resting fill pays the maker fee, a sale at
  the bid the taker fee.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from prediction_bot.candles import candle_time, candle_value, fetch_candles
from prediction_bot.clv_report import _Schedule, event_of, fee_cents
from prediction_bot.results import tracked_kickoffs

if TYPE_CHECKING:
    from prediction_bot.venues.kalshi import KalshiClient

log = logging.getLogger(__name__)

MARK = timedelta(minutes=5)
PAGE_MINUTES = 4000  # Kalshi: at most 5,000 candles per request
IN_GAME_HOURS = 8
MAX_ATTEMPTS = 3
NEAR_MISS_REASONS = ("net_edge", "entry_window", "price_floor", "thin_market")
EXIT_RULES = ("double", "plus10", "plus20", "stop_half")
EXIT_LABELS = {
    "hold": "hold to the end",
    "double": "sell at 2x entry",
    "plus10": "sell at entry +10c",
    "plus20": "sell at entry +20c",
    "stop_half": "stop at half the entry",
}
RESTING_OFFSETS = (1, 2, 3)


def _utc(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


# --------------------------------------------------------------------------- compact


def _bid(value: Decimal | None) -> Decimal | None:
    return value if value is not None and value > 0 else None


def _ask(value: Decimal | None) -> Decimal | None:
    return value if value is not None and value < 1 else None


def _floor_mark(at: datetime) -> datetime:
    seconds = int(at.timestamp())
    return datetime.fromtimestamp(seconds - seconds % 300, timezone.utc)


def compact(
    candles: Sequence[dict[str, Any]], start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """5-minute marks in (start, end] and the extremes, from 1-minute candles whose end
    time falls in (start, end]. Values are YES-side dollars as Decimal strings."""
    rows = sorted(
        ((at, c) for c in candles if (at := candle_time(c)) is not None and start < at <= end),
        key=lambda item: item[0],
    )
    if not rows:
        return []
    out: list[dict[str, Any]] = []
    bid: Decimal | None = None
    ask: Decimal | None = None
    max_bid: tuple[Decimal, datetime] | None = None
    min_ask: tuple[Decimal, datetime] | None = None
    mark = _floor_mark(rows[0][0])
    if mark < rows[0][0]:
        mark += MARK
    high: Decimal | None = None
    low: Decimal | None = None
    i = 0
    last_mark = min(end, _floor_mark(rows[-1][0]) + MARK)
    while mark <= last_mark:
        while i < len(rows) and rows[i][0] <= mark:
            at, c = rows[i]
            # Kalshi reports an empty side as bid 0 / ask 1: no quote (as parse_market).
            close_bid = candle_value(c, "yes_bid", "close")
            close_ask = candle_value(c, "yes_ask", "close")
            if close_bid is not None:
                bid = _bid(close_bid)
            if close_ask is not None:
                ask = _ask(close_ask)
            bh = _bid(candle_value(c, "yes_bid", "high"))
            al = _ask(candle_value(c, "yes_ask", "low"))
            if bh is not None and (max_bid is None or bh > max_bid[0]):
                max_bid = (bh, at)
            if al is not None and (min_ask is None or al < min_ask[0]):
                min_ask = (al, at)
            th = candle_value(c, "price", "high")
            tl = candle_value(c, "price", "low")
            if th is not None:
                high = th if high is None else max(high, th)
            if tl is not None:
                low = tl if low is None else min(low, tl)
            i += 1
        out.append(
            {
                "kind": "mark",
                "at": mark,
                "yes_bid": bid,
                "yes_ask": ask,
                "trade_high": high,
                "trade_low": low,
            }
        )
        high = low = None
        mark += MARK
    if max_bid is not None:
        out.append({"kind": "max_bid", "at": max_bid[1], "yes_bid": max_bid[0]})
    if min_ask is not None:
        out.append({"kind": "min_ask", "at": min_ask[1], "yes_ask": min_ask[0]})
    return out


# ----------------------------------------------------------------------------- fetch


@dataclass
class PathTarget:
    ticker: str
    phase: str  # pre | in
    start: datetime
    end: datetime

    @property
    def calls(self) -> int:
        minutes = max(1, int((self.end - self.start).total_seconds() // 60))
        return -(-minutes // PAGE_MINUTES)


def _first_fills(conn: sqlite3.Connection) -> dict[str, datetime]:
    out: dict[str, datetime] = {}
    for sql in (
        "SELECT ticker,created_at FROM fills",
        "SELECT ticker,fill_queue_at FROM maker_shadow WHERE fill_queue_at IS NOT NULL",
    ):
        for ticker, raw in conn.execute(sql):
            at = _utc(raw)
            if at is not None and (str(ticker) not in out or at < out[str(ticker)]):
                out[str(ticker)] = at
    return out


def tracked_tickers(conn: sqlite3.Connection) -> set[str]:
    """Tickers with a fill, a practice-order fill or a v3 near miss with a clean close."""
    reasons = ",".join(f"'{r}'" for r in NEAR_MISS_REASONS)
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT ticker FROM fills UNION SELECT ticker FROM maker_shadow "
            "WHERE fill_queue_at IS NOT NULL UNION SELECT ticker FROM shadow_decisions "
            f"WHERE rules_version='v3' AND would_trade=0 AND reason IN ({reasons}) "
            "AND clv_status='ok'"
        )
    }


def due_targets(conn: sqlite3.Connection, now: datetime) -> list[PathTarget]:
    """Windows still to fetch for settled tracked tickers, newest kickoff first."""
    settled = {str(r[0]) for r in conn.execute("SELECT ticker FROM market_results")}
    done = {
        (str(t), str(p))
        for t, p, s, a in conn.execute(
            "SELECT ticker,phase,status,attempts FROM price_path_fetches"
        )
        if s == "done" or int(a) >= MAX_ATTEMPTS
    }
    kickoffs = tracked_kickoffs(conn)
    fills = _first_fills(conn)
    out: list[PathTarget] = []
    for ticker in tracked_tickers(conn) & settled:
        kick = kickoffs.get(ticker, (None, now))[0]
        if kick is None:
            continue
        if (ticker, "in") not in done:
            out.append(
                PathTarget(ticker, "in", kick, min(kick + timedelta(hours=IN_GAME_HOURS), now))
            )
        first = fills.get(ticker)
        if first is not None and first < kick and (ticker, "pre") not in done:
            out.append(PathTarget(ticker, "pre", first, kick))
    out.sort(key=lambda t: (kickoffs[t.ticker][0], t.ticker, t.phase), reverse=True)
    return out


def _fetch(kalshi: KalshiClient, target: PathTarget) -> list[dict[str, Any]]:
    candles: list[dict[str, Any]] = []
    start = target.start - timedelta(minutes=1)
    while start < target.end:
        stop = min(start + timedelta(minutes=PAGE_MINUTES), target.end)
        candles.extend(fetch_candles(kalshi, target.ticker, start, stop))
        start = stop
    return candles


@dataclass
class PathsResult:
    due: int = 0
    calls: int = 0
    fetched: int = 0
    rows: int = 0
    failed: int = 0


def sync_paths(
    conn: sqlite3.Connection,
    kalshi: KalshiClient,
    *,
    max_calls: int,
    now: datetime | None = None,
) -> PathsResult:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    out = PathsResult()
    targets = due_targets(conn, now)
    out.due = len(targets)
    for target in targets:
        if out.calls + target.calls > max_calls:
            break
        out.calls += target.calls
        stamp = now.isoformat()
        try:
            candles = _fetch(kalshi, target)
        except Exception:  # noqa: BLE001 - a bad ticker must not stop the others
            log.exception("paths-sync: candles failed for %s", target.ticker)
            conn.execute(
                "INSERT INTO price_path_fetches (ticker,phase,status,attempts,fetched_at,rows) "
                "VALUES (?,?,'failed',1,?,0) ON CONFLICT(ticker,phase) DO UPDATE SET "
                "status='failed',attempts=attempts+1,fetched_at=excluded.fetched_at",
                (target.ticker, target.phase, stamp),
            )
            conn.commit()
            out.failed += 1
            continue
        rows = compact(candles, target.start, target.end)
        conn.executemany(
            "INSERT INTO price_paths (ticker,phase,kind,at,yes_bid,yes_ask,trade_high,"
            "trade_low,fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    target.ticker,
                    target.phase,
                    r["kind"],
                    r["at"].isoformat(),
                    *(
                        None if r.get(k) is None else str(r[k])
                        for k in ("yes_bid", "yes_ask", "trade_high", "trade_low")
                    ),
                    stamp,
                )
                for r in rows
            ],
        )
        conn.execute(
            "INSERT INTO price_path_fetches (ticker,phase,status,attempts,fetched_at,rows) "
            "VALUES (?,?,'done',1,?,?) ON CONFLICT(ticker,phase) DO UPDATE SET "
            "status='done',attempts=attempts+1,fetched_at=excluded.fetched_at,rows=excluded.rows",
            (target.ticker, target.phase, stamp, len(rows)),
        )
        conn.commit()
        out.fetched += 1
        out.rows += len(rows)
    return out


def format_paths(result: PathsResult) -> str:
    return (
        f"paths-sync: {result.fetched} windows stored ({result.rows} rows) from "
        f"{result.calls} candle calls; {result.failed} failed; "
        f"{max(0, result.due - result.fetched - result.failed)} windows left for later runs"
    )


# ----------------------------------------------------------------------------- books


def _marks(
    conn: sqlite3.Connection, phase: str
) -> dict[str, list[tuple[datetime, Any, Any, Any, Any]]]:
    out: dict[str, list[tuple[datetime, Any, Any, Any, Any]]] = {}
    for ticker, at, bid, ask, high, low in conn.execute(
        "SELECT ticker,at,yes_bid,yes_ask,trade_high,trade_low FROM price_paths "
        "WHERE phase=? AND kind='mark' ORDER BY ticker,at",
        (phase,),
    ):
        when = _utc(at)
        if when is not None:
            out.setdefault(str(ticker), []).append(
                (when, _bid(_dec(bid)), _ask(_dec(ask)), _dec(high), _dec(low))
            )
    return out


def _side_bid(side: str, yes_bid: Decimal | None, yes_ask: Decimal | None) -> Decimal | None:
    if side == "yes":
        return yes_bid
    return None if yes_ask is None else Decimal(1) - yes_ask


def exit_at(
    side: str,
    entry: Decimal,
    marks: Sequence[tuple[datetime, Any, Any, Any, Any]],
    rule: str,
) -> Decimal | None:
    """Side bid at the first in-game mark that triggers `rule`, else None (held)."""
    target = {
        "double": entry * 2,
        "plus10": entry + Decimal("0.10"),
        "plus20": entry + Decimal("0.20"),
    }.get(rule)
    for _at, yes_bid, yes_ask, _h, _l in marks:
        bid = _side_bid(side, yes_bid, yes_ask)
        if bid is None:
            continue
        if rule == "stop_half":
            if bid <= entry / 2:
                return bid
        elif target is not None and bid >= target:
            return bid
    return None


def _group_stats(values: Sequence[float], events: Sequence[str]) -> dict[str, Any]:
    from prediction_bot.books_report import stats

    return stats(values, events)


def replay_book(
    conn: sqlite3.Connection,
    results: dict[str, str],
    quotes: dict[str, tuple[Decimal, Decimal, datetime]],
    schedule: _Schedule,
) -> dict[str, Any]:
    from prediction_bot.books_report import band10

    marks = _marks(conn, "in")
    entries: list[dict[str, Any]] = []
    for ticker, side, price, tags in conn.execute("SELECT ticker,side,price,tags FROM fills"):
        p = _dec(price)
        style = "maker" if "maker" in str(tags or "").split(",") else "taker"
        fee = None if p is None else fee_cents(str(ticker), p, style, schedule)  # type: ignore[arg-type]
        if p is not None and fee is not None:
            entries.append(
                {"book": "fills", "ticker": str(ticker), "side": str(side), "entry": p, "fee": fee}
            )
    for ticker in tracked_tickers(conn):
        q = quotes.get(ticker)
        if q is None:
            continue
        mid = (q[0] + q[1]) / 2
        for side, entry in (("yes", mid), ("no", Decimal(1) - mid)):
            if Decimal(0) < entry < Decimal(1):
                fee = fee_cents(ticker, entry, "taker", schedule)
                if fee is not None:
                    entries.append(
                        {
                            "book": "kickoff_mid",
                            "ticker": ticker,
                            "side": side,
                            "entry": entry,
                            "fee": fee,
                        }
                    )
    rows: list[dict[str, Any]] = []
    for e in entries:
        result = results.get(e["ticker"])
        path = marks.get(e["ticker"])
        if result is None or not path:
            continue
        held = (100.0 if result == e["side"] else 0.0) - float(e["entry"]) * 100 - e["fee"]
        values = {"hold": held}
        for rule in EXIT_RULES:
            sale = exit_at(e["side"], e["entry"], path, rule)
            if sale is None:
                values[rule] = held
            else:
                exit_fee = fee_cents(e["ticker"], sale, "taker", schedule) or 0.0
                values[rule] = (float(sale) - float(e["entry"])) * 100 - e["fee"] - exit_fee
        rows.append({**e, "event": event_of(e["ticker"]), "band": band10(e["entry"]), **values})
    out: dict[str, Any] = {}
    for book in ("fills", "kickoff_mid"):
        subset = [r for r in rows if r["book"] == book]
        bands: dict[str, Any] = {}
        for band in sorted({r["band"] for r in subset}, key=lambda b: int(b.split("-")[0])):
            in_band = [r for r in subset if r["band"] == band]
            bands[band] = {
                rule: _group_stats([r[rule] for r in in_band], [r["event"] for r in in_band])
                for rule in ("hold", *EXIT_RULES)
            }
        out[book] = {
            "all": {
                rule: _group_stats([r[rule] for r in subset], [r["event"] for r in subset])
                for rule in ("hold", *EXIT_RULES)
            },
            "by_band": bands,
        }
    return out


def ingame_calibration(conn: sqlite3.Connection, results: dict[str, str]) -> dict[str, Any]:
    from prediction_bot.books_report import _calibration

    points: list[tuple[float, bool, str]] = []
    for ticker, path in _marks(conn, "in").items():
        result = results.get(ticker)
        if result is None:
            continue
        for _at, bid, ask, _h, _l in path:
            if bid is None or ask is None:
                continue
            mid = float((bid + ask) / 2)
            points.append((mid, result == "yes", event_of(ticker)))
            points.append((1.0 - mid, result == "no", event_of(ticker)))
    return {
        "marks": len(points) // 2,
        "games": len({e for _, _, e in points}),
        "by_band": _calibration(points),
    }


def resting_exit_book(
    conn: sqlite3.Connection,
    quotes: dict[str, tuple[Decimal, Decimal, datetime]],
    schedule: _Schedule,
    buffer_for: Any,
) -> dict[str, Any]:
    """Practice resting orders with a fill (the clv-report maker_queue cohort)."""
    marks = _marks(conn, "pre")
    rows: list[dict[str, Any]] = []
    for ticker, side, price, fill_at in conn.execute(
        "SELECT ticker,side,price,fill_queue_at FROM maker_shadow "
        "WHERE COALESCE(rules_version,'v2')='v3' AND fill_queue_at IS NOT NULL "
        "AND clv_status='ok'"
    ):
        t, entry, filled = str(ticker), _dec(price), _utc(fill_at)
        q = quotes.get(t)
        if entry is None or filled is None or q is None or t not in marks:
            continue
        kick = q[2]
        deadline = kick - buffer_for(t)
        bid_t5 = q[0] if side == "yes" else Decimal(1) - q[1]
        fee_in = fee_cents(t, entry, "maker", schedule)
        if fee_in is None:
            continue
        values: dict[str, float] = {}
        kickoff_sale = (
            (float(bid_t5) - float(entry)) * 100
            - fee_in
            - (fee_cents(t, bid_t5, "taker", schedule) or 0.0)
        )
        values["kickoff_bid"] = kickoff_sale
        for offset in RESTING_OFFSETS:
            limit = entry + Decimal(offset) / 100
            hit = False
            for at, _b, _a, high, low in marks[t]:
                if at - MARK < filled or at > deadline:
                    continue
                if side == "yes":
                    hit = high is not None and high > limit
                else:
                    hit = low is not None and low < Decimal(1) - limit
                if hit:
                    break
            if hit and limit < 1:
                values[f"plus{offset}"] = (
                    float(offset) - fee_in - (fee_cents(t, limit, "maker", schedule) or 0.0)
                )
            else:
                values[f"plus{offset}"] = kickoff_sale
            values[f"plus{offset}_filled"] = 1.0 if hit else 0.0
        rows.append({"event": event_of(t), **values})
    events = [r["event"] for r in rows]
    out: dict[str, Any] = {"kickoff_bid": _group_stats([r["kickoff_bid"] for r in rows], events)}
    for offset in RESTING_OFFSETS:
        key = f"plus{offset}"
        out[key] = _group_stats([r[key] for r in rows], events)
        out[key]["fill_rate"] = sum(r[f"{key}_filled"] for r in rows) / len(rows) if rows else None
    return out


def paths_books(
    conn: sqlite3.Connection,
    results: dict[str, str],
    quotes: dict[str, tuple[Decimal, Decimal, datetime]],
    schedule: _Schedule,
) -> dict[str, Any]:
    from prediction_bot.config import Settings
    from prediction_bot.kickoffs import _sport_buffer

    try:
        stored = int(conn.execute("SELECT COUNT(*) FROM price_paths").fetchone()[0])
    except sqlite3.OperationalError:
        return {"stored_rows": 0}
    settings = Settings()
    return {
        "stored_rows": stored,
        "replay": replay_book(conn, results, quotes, schedule),
        "ingame_calibration": ingame_calibration(conn, results),
        "resting_exit": resting_exit_book(
            conn, quotes, schedule, lambda t: _sport_buffer(settings, t)
        ),
    }
