"""Price paths (pbot paths-sync) and the price-path books: in-game replay, in-game
calibration and the resting exit. Hand-computed examples, paging, caps, the archive."""

from __future__ import annotations

import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pytest_httpx import HTTPXMock

from prediction_bot import ledger_archive as la
from prediction_bot import price_paths as pp
from prediction_bot.books_report import books_report, format_books
from prediction_bot.paper.ledger import Ledger
from prediction_bot.venues.kalshi import KalshiClient
from tests.test_ledger_archive import FakeGh, _no_sleep

UTC = timezone.utc
KICK = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
NOW = KICK + timedelta(days=2)
EVENT = "KXNFLGAME-26NOV20AAABBB"
T = f"{EVENT}-AAA"
BASE = "https://kalshi.test/trade-api/v2"
CANDLES_URL = re.compile(r"https://kalshi\.test/trade-api/v2/series/.*/candlesticks.*")


def candle(
    at: datetime, bid: str, ask: str, high: str | None = None, low: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "end_period_ts": int(at.timestamp()),
        "yes_bid": {"close_dollars": bid, "high_dollars": bid, "low_dollars": bid},
        "yes_ask": {"close_dollars": ask, "high_dollars": ask, "low_dollars": ask},
    }
    if high is not None or low is not None:
        out["price"] = {"high_dollars": high or low, "low_dollars": low or high}
    return out


def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "paper.sqlite", Decimal("1000"))


def store(led: Ledger, ticker: str, phase: str, rows: list[dict[str, Any]]) -> None:
    led.conn.executemany(
        "INSERT INTO price_paths (ticker,phase,kind,at,yes_bid,yes_ask,trade_high,trade_low,"
        "fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                ticker,
                phase,
                r["kind"],
                r["at"].isoformat(),
                *(
                    None if r.get(k) is None else str(r[k])
                    for k in ("yes_bid", "yes_ask", "trade_high", "trade_low")
                ),
                NOW.isoformat(),
            )
            for r in rows
        ],
    )
    led.conn.commit()


def t5_quote(led: Ledger, ticker: str, bid: str, ask: str) -> None:
    led.conn.execute(
        "INSERT INTO closing_quotes VALUES (?,?,?,?,?,?,?,?)",
        (ticker, KICK.isoformat(), 5, bid, ask, str((Decimal(bid) + Decimal(ask)) / 2), "t", "s"),
    )


# --- compact ---------------------------------------------------------------------------


def test_compact_keeps_five_minute_marks_and_the_extremes() -> None:
    candles = [
        candle(KICK + timedelta(minutes=1), "0.40", "0.42", high="0.41"),
        candle(KICK + timedelta(minutes=3), "0.45", "0.47", high="0.46", low="0.44"),
        candle(KICK + timedelta(minutes=8), "0.30", "0.31", low="0.30"),
        candle(KICK + timedelta(minutes=13), "0.38", "0.40"),
        candle(KICK + timedelta(minutes=30), "0.99", "1.00"),  # outside (start, end]
    ]
    rows = pp.compact(candles, KICK, KICK + timedelta(minutes=15))
    marks = [r for r in rows if r["kind"] == "mark"]
    assert [(r["at"] - KICK, r["yes_bid"], r["yes_ask"]) for r in marks] == [
        (timedelta(minutes=5), Decimal("0.45"), Decimal("0.47")),
        (timedelta(minutes=10), Decimal("0.30"), Decimal("0.31")),
        (timedelta(minutes=15), Decimal("0.38"), Decimal("0.40")),
    ]
    assert (marks[0]["trade_high"], marks[0]["trade_low"]) == (Decimal("0.46"), Decimal("0.41"))
    [max_bid] = [r for r in rows if r["kind"] == "max_bid"]
    [min_ask] = [r for r in rows if r["kind"] == "min_ask"]
    assert (max_bid["yes_bid"], max_bid["at"]) == (Decimal("0.45"), KICK + timedelta(minutes=3))
    assert (min_ask["yes_ask"], min_ask["at"]) == (Decimal("0.31"), KICK + timedelta(minutes=8))


def test_an_empty_book_side_is_no_quote_and_never_fakes_a_stop() -> None:
    """Kalshi reports an empty ask as 1.00: that is no quote, not a NO bid of 0."""
    rows = pp.compact(
        [
            candle(KICK + timedelta(minutes=2), "0.70", "0.72"),
            candle(KICK + timedelta(minutes=7), "0.71", "1.0000"),
        ],
        KICK,
        KICK + timedelta(minutes=10),
    )
    marks = [r for r in rows if r["kind"] == "mark"]
    assert [m["yes_ask"] for m in marks] == [Decimal("0.72"), None]
    [min_ask] = [r for r in rows if r["kind"] == "min_ask"]
    assert min_ask["yes_ask"] == Decimal("0.72")
    path = [(m["at"], m["yes_bid"], m["yes_ask"], None, None) for m in marks]
    # NO bought at 28c: its bid is 1 - yes_ask, unknown at the second mark.
    assert pp.exit_at("no", Decimal("0.28"), path, "stop_half") is None


# --- fetch ------------------------------------------------------------------------------


def _tracked(led: Ledger, fill_at: datetime) -> None:
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,"
        "commence_time) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            fill_at.isoformat(),
            "sportsbook_v3",
            T,
            "yes",
            "0.40",
            "10",
            "0.17",
            "0.45",
            KICK.isoformat(),
        ),
    )
    led.conn.execute("INSERT INTO market_results VALUES (?,?,?,?)", (T, EVENT, "yes", "t"))
    led.conn.commit()


def test_sync_pages_long_windows_caps_calls_and_never_fetches_twice(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    led = ledger(tmp_path)
    _tracked(led, KICK - timedelta(days=5))  # 7,200 pre-game minutes: two pages
    targets = pp.due_targets(led.conn, NOW)
    assert {(t.phase, t.calls) for t in targets} == {("in", 1), ("pre", 2)}
    seen: list[tuple[int, int]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        start, end = int(request.url.params["start_ts"]), int(request.url.params["end_ts"])
        seen.append((start, end))
        assert (end - start) // 60 <= 5000
        at = datetime.fromtimestamp(end, UTC)
        return httpx.Response(200, json={"candlesticks": [candle(at, "0.5", "0.52")]})

    httpx_mock.add_callback(serve, url=CANDLES_URL, is_reusable=True)
    # The pre-game window (2 calls) goes first and fills the cap of 2; the in-game
    # window (1 call) waits for the next run.
    first = pp.sync_paths(led.conn, KalshiClient(BASE), max_calls=2, now=NOW)
    assert (first.fetched, first.calls) == (1, 2)
    second = pp.sync_paths(led.conn, KalshiClient(BASE), max_calls=2, now=NOW)
    assert (second.fetched, second.calls) == (1, 1)
    assert len(seen) == 3
    assert pp.due_targets(led.conn, NOW) == []
    third = pp.sync_paths(led.conn, KalshiClient(BASE), max_calls=10, now=NOW)
    assert third.calls == 0 and len(seen) == 3
    phases = {r[0] for r in led.conn.execute("SELECT phase FROM price_paths")}
    assert phases == {"pre", "in"}


def test_unsettled_or_untracked_tickers_are_not_fetched(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    _tracked(led, KICK - timedelta(hours=3))
    led.conn.execute("DELETE FROM market_results")
    led.conn.commit()
    assert pp.due_targets(led.conn, NOW) == []


# --- books ------------------------------------------------------------------------------


def test_in_game_replay_hand_computed(tmp_path: Path) -> None:
    """A real fill: YES at 40c (taker, 1.68c fee); the market settles NO.
    In-game bids: 50c, 62c, 85c, 15c. Hold: -40 - 1.68 = -41.68.
    2x (80c): first at 85c -> 45 - 1.68 - 7*.85*.15 (0.8925) = 42.4275.
    +10c (50c): first at 50c -> 10 - 1.68 - 1.75 = 6.57.
    +20c (60c): first at 62c -> 22 - 1.68 - 7*.62*.38 (1.6492) = 18.6708.
    Stop at half (20c): first at 15c -> -25 - 1.68 - 7*.15*.85 (0.8925) = -27.5725."""
    led = ledger(tmp_path)
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,tags) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("t", "sportsbook_v3", T, "yes", "0.40", "10", "0.17", "0.45", "value"),
    )
    led.conn.execute("INSERT INTO market_results VALUES (?,?,?,?)", (T, EVENT, "no", "t"))
    bids = ("0.50", "0.62", "0.85", "0.15")
    store(
        led,
        T,
        "in",
        [
            {
                "kind": "mark",
                "at": KICK + timedelta(minutes=5 * (i + 1)),
                "yes_bid": b,
                "yes_ask": str(Decimal(b) + Decimal("0.01")),
            }
            for i, b in enumerate(bids)
        ],
    )
    report = books_report(led.conn)["paths"]
    fills = report["replay"]["fills"]["all"]
    assert fills["hold"]["mean"] == pytest.approx(-41.68)
    assert fills["double"]["mean"] == pytest.approx(42.4275)
    assert fills["plus10"]["mean"] == pytest.approx(6.57)
    assert fills["plus20"]["mean"] == pytest.approx(18.6708)
    assert fills["stop_half"]["mean"] == pytest.approx(-27.5725)
    assert list(report["replay"]["fills"]["by_band"]) == ["40-50c"]
    # In-game calibration: 4 marks, both sides; YES mids 50.5, 62.5, 85.5, 15.5 lost.
    cal = report["ingame_calibration"]
    assert cal["marks"] == 4 and cal["games"] == 1
    assert cal["by_band"]["60-70c"]["won"] == 0 and cal["by_band"]["30-40c"]["won"] == 100
    assert cal["by_band"]["10-20c"]["won"] == 50
    assert "In-game replay" in format_books(books_report(led.conn))


def test_kickoff_mid_entries_cover_both_sides_of_tracked_markets(tmp_path: Path) -> None:
    """Near miss on T; T-5 quote 30/32 (mid 31c). NO entered at 69c, taker fee
    7*.69*.31 = 1.4973; the market settles NO: hold = 100 - 69 - 1.4973 = 29.5027.
    YES entered at 31c: hold = -31 - 1.4973 = -32.4973."""
    led = ledger(tmp_path)
    led.conn.execute(
        "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,side,"
        "would_trade,reason,clv_status) VALUES (?,?,?,?,?,?,?,?,?)",
        ("t", "v3", "2-24h", "sportsbook_v3", T, "yes", 0, "net_edge", "ok"),
    )
    t5_quote(led, T, "0.30", "0.32")
    led.conn.execute("INSERT INTO market_results VALUES (?,?,?,?)", (T, EVENT, "no", "t"))
    store(
        led,
        T,
        "in",
        [{"kind": "mark", "at": KICK + timedelta(minutes=5), "yes_bid": "0.3", "yes_ask": "0.32"}],
    )
    by_band = books_report(led.conn)["paths"]["replay"]["kickoff_mid"]["by_band"]
    assert by_band["60-70c"]["hold"]["mean"] == pytest.approx(29.5027)
    assert by_band["30-40c"]["hold"]["mean"] == pytest.approx(-32.4973)


def test_resting_exit_hand_computed(tmp_path: Path) -> None:
    """Practice order filled YES at 40c (maker fee 1.75*.4*.6 = 0.42c) at T-60m.
    Pre-game windows: trades up to 41.5c in the window starting at the fill, 41c later,
    42.5c in a window that ends after the kickoff buffer (T-15m), which never counts.
    T-5 quote: bid 38c (taker exit fee 7*.38*.62 = 1.6492c).
    +1c (41c): filled (41.5 > 41) -> 1 - 0.42 - maker fee at 41c (1.75*.41*.59=0.423325)
    = 0.156675. +2c (42c), +3c (43c): never traded through -> sold at the T-5 bid:
    -2 - 0.42 - 1.6492 = -4.0692."""
    led = ledger(tmp_path)
    filled = KICK - timedelta(minutes=60)
    led.conn.execute(
        "INSERT INTO maker_shadow (created_at,ticker,side,position_key,price,size,fair,"
        "maker_fee,status,status_at,event_ticker,expires_at,commence_time,rules_version,"
        "fill_queue_at,clv_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "t",
            T,
            "yes",
            "k",
            "0.40",
            "10",
            "0.45",
            "0",
            "filled",
            "t",
            EVENT,
            "t",
            KICK.isoformat(),
            "v3",
            filled.isoformat(),
            "ok",
        ),
    )
    t5_quote(led, T, "0.38", "0.40")
    led.conn.execute("INSERT INTO market_results VALUES (?,?,?,?)", (T, EVENT, "yes", "t"))
    store(
        led,
        T,
        "pre",
        [
            # Window (T-65, T-60] started before the fill: ignored even though it traded.
            {
                "kind": "mark",
                "at": filled,
                "yes_bid": "0.39",
                "yes_ask": "0.41",
                "trade_high": "0.45",
                "trade_low": "0.39",
            },
            {
                "kind": "mark",
                "at": filled + timedelta(minutes=5),
                "yes_bid": "0.39",
                "yes_ask": "0.41",
                "trade_high": "0.415",
                "trade_low": "0.40",
            },
            {
                "kind": "mark",
                "at": filled + timedelta(minutes=10),
                "yes_bid": "0.39",
                "yes_ask": "0.41",
                "trade_high": "0.41",
                "trade_low": "0.40",
            },
            {
                "kind": "mark",
                "at": KICK - timedelta(minutes=10),
                "yes_bid": "0.39",
                "yes_ask": "0.41",
                "trade_high": "0.425",
                "trade_low": "0.40",
            },
        ],
    )
    rest = books_report(led.conn)["paths"]["resting_exit"]
    assert rest["kickoff_bid"]["mean"] == pytest.approx(-4.0692)
    assert rest["plus1"]["mean"] == pytest.approx(0.156675)
    assert rest["plus1"]["fill_rate"] == 1.0
    assert rest["plus2"]["mean"] == pytest.approx(-4.0692)
    assert rest["plus3"]["fill_rate"] == 0.0


def test_a_no_side_resting_sell_fills_when_yes_trades_below_one_minus_the_limit(
    tmp_path: Path,
) -> None:
    """NO bought at 40c; a sell at 41c NO fills when YES trades below 59c (58c here); a
    sell at 42c NO needs YES below 58c, which never happens."""
    led = ledger(tmp_path)
    filled = KICK - timedelta(minutes=60)
    led.conn.execute(
        "INSERT INTO maker_shadow (created_at,ticker,side,position_key,price,size,fair,"
        "maker_fee,status,status_at,event_ticker,expires_at,commence_time,rules_version,"
        "fill_queue_at,clv_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "t",
            T,
            "no",
            "k",
            "0.40",
            "10",
            "0.45",
            "0",
            "filled",
            "t",
            EVENT,
            "t",
            KICK.isoformat(),
            "v3",
            filled.isoformat(),
            "ok",
        ),
    )
    t5_quote(led, T, "0.60", "0.62")
    store(
        led,
        T,
        "pre",
        [
            {
                "kind": "mark",
                "at": filled + timedelta(minutes=5),
                "yes_bid": "0.6",
                "yes_ask": "0.62",
                "trade_high": "0.61",
                "trade_low": "0.58",
            }
        ],
    )
    rest = books_report(led.conn)["paths"]["resting_exit"]
    assert (rest["plus1"]["fill_rate"], rest["plus2"]["fill_rate"]) == (1.0, 0.0)


def test_books_report_without_paths_says_so(tmp_path: Path) -> None:
    text = format_books(books_report(ledger(tmp_path).conn))
    assert "no price paths stored yet" in text


# --- archive ----------------------------------------------------------------------------


def test_the_daily_archive_moves_old_price_paths_and_full_history_restores_them(
    tmp_path: Path,
) -> None:
    led = Ledger(tmp_path / "hot.sqlite", Decimal("1000"))
    old = [
        {"kind": "mark", "at": KICK + timedelta(minutes=5 * i), "yes_bid": "0.4", "yes_ask": "0.42"}
        for i in range(1, 4)
    ]
    store(led, T, "in", old)
    led.conn.execute(
        "UPDATE price_paths SET fetched_at=?", ((NOW - timedelta(days=10)).isoformat(),)
    )
    store(led, f"{EVENT}-BBB", "in", old[:1])  # fetched NOW: recent, stays
    led.conn.commit()
    before = led.conn.execute("SELECT * FROM price_paths ORDER BY id").fetchall()
    selected = la.select_archivable(led.conn, NOW)
    assert selected["price_paths"] == [1, 2, 3]
    gh = FakeGh()
    result = la.run_archive(gh, led.conn, tmp_path, now=NOW, sleep=_no_sleep)
    assert result.status == "archived" and result.rows["price_paths"] == 3
    assert led.conn.execute("SELECT id FROM price_paths").fetchall() == [(4,)]
    full = tmp_path / "full.sqlite"
    shutil.copyfile(tmp_path / "hot.sqlite", full)
    conn = sqlite3.connect(full)
    la.fetch_full_history(gh, conn, tmp_path, sleep=_no_sleep)
    assert conn.execute("SELECT * FROM price_paths ORDER BY id").fetchall() == before
