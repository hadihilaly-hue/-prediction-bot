"""Results for every tracked market (pbot results-sync) and the fake books
(books_report.py): one hand-computed example per book."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pytest_httpx import HTTPXMock

from prediction_bot.books_report import (
    band10,
    books_html,
    books_report,
    format_books,
    gap_bucket,
    stats,
)
from prediction_bot.config import Settings
from prediction_bot.dashboard import render_dashboard
from prediction_bot.paper.ledger import Ledger
from prediction_bot.results import MISS_LIMIT, due_tickers, results_map, sync_results
from prediction_bot.venues.kalshi import KalshiClient

BASE = "https://kalshi.test/trade-api/v2"
MARKETS_URL = re.compile(r"https://kalshi\.test/trade-api/v2/markets.*")
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
OLD = "KXNFLGAME-26NOV20AAABBB"
NEW = "KXNFLGAME-26NOV28CCCDDD"


def market(ticker: str, status: str = "finalized", result: str = "") -> dict[str, Any]:
    return {
        "ticker": ticker,
        "event_ticker": ticker.rsplit("-", 1)[0],
        "title": ticker,
        "status": status,
        "result": result,
    }


def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "paper.sqlite", Decimal("1000"))


def quote(led: Ledger, ticker: str, kickoff: datetime, bid: str, ask: str, t: int = 5) -> None:
    led.conn.execute(
        "INSERT INTO closing_quotes VALUES (?,?,?,?,?,?,?,?)",
        (
            ticker,
            kickoff.isoformat(),
            t,
            bid,
            ask,
            str((Decimal(bid) + Decimal(ask)) / 2),
            kickoff.isoformat(),
            "kalshi_candles_1m",
        ),
    )
    led.conn.commit()


# --- Part 1: results-sync ---------------------------------------------------------------


def test_sync_records_results_newest_first_and_marks_pending_void_unavailable(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    led = ledger(tmp_path)
    quote(led, f"{OLD}-AAA", NOW - timedelta(days=11), "0.40", "0.42")
    quote(led, f"{OLD}-BBB", NOW - timedelta(days=11), "0.58", "0.60")
    quote(led, f"{NEW}-CCC", NOW - timedelta(days=3), "0.30", "0.32")
    quote(led, f"{NEW}-DDD", NOW - timedelta(days=3), "0.68", "0.70")
    # Not due yet: kickoff only 2 hours ago.
    quote(led, "KXNFLGAME-26DEC01EEEFFF-EEE", NOW - timedelta(hours=2), "0.5", "0.52")
    assert due_tickers(led.conn, NOW) == [f"{NEW}-DDD", f"{NEW}-CCC", f"{OLD}-BBB", f"{OLD}-AAA"]

    httpx_mock.add_response(
        url=MARKETS_URL,
        json={
            "markets": [
                market(f"{NEW}-CCC", result="no"),
                market(f"{NEW}-DDD", result="yes"),
                market(f"{OLD}-AAA", status="finalized", result="void"),
                # OLD-BBB is missing from the answer.
            ]
        },
    )
    result = sync_results(led.conn, KalshiClient(BASE), max_batches=10, now=NOW)
    assert (result.recorded, result.void, result.pending, result.unavailable) == (2, 1, 1, 0)
    assert results_map(led.conn) == {f"{NEW}-CCC": "no", f"{NEW}-DDD": "yes"}
    [request] = httpx_mock.get_requests()
    assert request.url.params["tickers"] == f"{NEW}-DDD,{NEW}-CCC,{OLD}-BBB,{OLD}-AAA"
    assert "status" not in request.url.params  # status=None, as settle_open_positions
    # Results and void tickers are never asked again; the missing one is retried until
    # it has been missing MISS_LIMIT times, then marked unavailable.
    for _ in range(MISS_LIMIT - 1):
        httpx_mock.add_response(url=MARKETS_URL, json={"markets": []})
    for _ in range(MISS_LIMIT - 1):
        assert due_tickers(led.conn, NOW) == [f"{OLD}-BBB"]
        sync_results(led.conn, KalshiClient(BASE), max_batches=10, now=NOW)
    assert due_tickers(led.conn, NOW) == []
    status = led.conn.execute(
        "SELECT status FROM market_result_checks WHERE ticker=?", (f"{OLD}-BBB",)
    ).fetchone()
    assert status == ("unavailable",)


def test_sync_caps_batches_and_backfills_the_rest_on_later_runs(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    led = ledger(tmp_path)
    for i in range(120):
        quote(
            led, f"KXNFLGAME-26NOV01G{i:03d}-AAA", NOW - timedelta(days=30, hours=i), "0.4", "0.42"
        )
    httpx_mock.add_callback(
        lambda request: httpx.Response(
            200,
            json={
                "markets": [
                    market(t, result="yes") for t in request.url.params["tickers"].split(",")
                ]
            },
        ),
        url=MARKETS_URL,
        is_reusable=True,
    )
    first = sync_results(led.conn, KalshiClient(BASE), max_batches=2, now=NOW)
    assert (first.batches, first.recorded, first.left) == (2, 100, 20)
    second = sync_results(led.conn, KalshiClient(BASE), max_batches=2, now=NOW)
    assert (second.batches, second.recorded, second.left) == (1, 20, 0)
    assert len(results_map(led.conn)) == 120


def test_sync_copies_settlements_uses_every_source_and_stops_on_an_error(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    led = ledger(tmp_path)
    led.conn.execute(
        "INSERT INTO settlements VALUES (?,?,?,?)", ("KXNFLGAME-26NOV01SETTLD-A", "x", "no", "0")
    )
    kickoff = (NOW - timedelta(days=2)).isoformat()
    led.conn.execute(
        "INSERT INTO maker_shadow (created_at,ticker,side,position_key,price,size,fair,"
        "maker_fee,status,status_at,event_ticker,expires_at,commence_time) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "t",
            "KXNFLGAME-26NOV29MS-A",
            "yes",
            "k",
            "0.5",
            "1",
            "0.5",
            "0",
            "open",
            "t",
            "e",
            "t",
            kickoff,
        ),
    )
    led.conn.commit()
    assert due_tickers(led.conn, NOW) == ["KXNFLGAME-26NOV29MS-A"]
    httpx_mock.add_response(url=MARKETS_URL, status_code=500, text="boom")
    result = sync_results(led.conn, KalshiClient(BASE), max_batches=3, now=NOW)
    assert result.seeded == 1 and result.error is not None and result.batches == 0
    assert results_map(led.conn) == {"KXNFLGAME-26NOV01SETTLD-A": "no"}
    assert led.conn.execute("SELECT event_ticker FROM market_results").fetchone() == (
        "KXNFLGAME-26NOV01SETTLD",
    )


def test_results_sync_setting_default() -> None:
    assert Settings(_env_file=None).results_sync_max_batches == 10  # type: ignore[call-arg]


# --- Part 2: the books ------------------------------------------------------------------

FILL = f"{OLD}-AAA"


def _fill(led: Ledger, ticker: str = FILL, price: str = "0.40", clv_bid: str = "3") -> None:
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,"
        "clv_kalshi_bid,clv_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            "2026-11-19T00:00:00+00:00",
            "sportsbook_v3",
            ticker,
            "yes",
            price,
            "10",
            "0.17",
            "0.45",
            clv_bid,
            "ok",
        ),
    )
    led.conn.commit()


def test_kickoff_cashout_book_hand_computed(tmp_path: Path) -> None:
    """Bought YES at 40c, bid 43c at T-5 (clv_kalshi_bid +3c). Taker fees, cents:
    entry 7 * .40 * .60 = 1.68, exit 7 * .43 * .57 = 1.7157. Sold: 3 - 1.68 - 1.7157 =
    -0.3957. Held (YES won): 100 - 40 - 1.68 = 58.32."""
    led = ledger(tmp_path)
    _fill(led)
    led.conn.execute("INSERT INTO market_results VALUES (?,?,?,?)", (FILL, OLD, "yes", "t"))
    led.conn.commit()
    fills = books_report(led.conn)["cashout"]["fills"]["all"]
    assert fills["rows"] == 1 and fills["games"] == 1
    assert fills["mean"] == pytest.approx(-0.3957)
    assert fills["with_result"]["hold"]["mean"] == pytest.approx(58.32)
    assert fills["label"] == "too early (1 of 30 games)"


def test_kickoff_entry_book_and_calibration_hand_computed(tmp_path: Path) -> None:
    """T-5 quote: YES bid 30c / ask 32c; the market settled NO.
    YES bought at 32c lost: -32 - 7 * .32 * .68 = -33.5232.
    NO bought at 1 - .30 = 70c won: 100 - 70 - 7 * .70 * .30 = 28.53.
    Kalshi YES mid 31c, outcome 0: Brier .31^2 = .0961.
    A near miss on YES at 30c with a sharp close of +5c (power) -> sharp YES fair 35c:
    Brier .35^2 = .1225; sharp minus Kalshi mid = +4c on YES (3c+), -4c on NO (<0)."""
    led = ledger(tmp_path)
    kickoff = NOW - timedelta(days=5)
    quote(led, FILL, kickoff, "0.30", "0.32")
    led.conn.execute("INSERT INTO market_results VALUES (?,?,?,?)", (FILL, OLD, "no", "t"))
    led.conn.execute(
        "INSERT INTO shadow_decisions (created_at,window,strategy,ticker,side,would_trade,"
        "reason,price,clv_sharp_close,clv_sharp_close_shin,clv_sharp_close_mult) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("t", "2-24h", "sportsbook_v3", FILL, "yes", 0, "net_edge", "0.30", "5", "4", "6"),
    )
    led.conn.commit()
    report = books_report(led.conn)
    entry = report["entry"]
    assert entry["by_band"]["30-40c"]["mean"] == pytest.approx(-33.5232)
    assert entry["by_band"]["70-80c"]["mean"] == pytest.approx(28.53)
    assert entry["all"]["rows"] == 2 and entry["all"]["games"] == 1
    assert entry["all"]["mean"] == pytest.approx((-33.5232 + 28.53) / 2)
    power = entry["by_sharp_gap"]["power"]
    assert power["3c+"]["mean"] == pytest.approx(-33.5232)
    assert power["<0"]["mean"] == pytest.approx(28.53)
    cal = report["calibration"]
    assert cal["kalshi"]["brier"] == pytest.approx(0.0961)
    assert cal["kalshi"]["by_band"]["30-40c"]["won"] == 0
    assert cal["kalshi"]["by_band"]["60-70c"]["won"] == 100
    assert cal["sharp"]["power"]["brier"] == pytest.approx(0.1225)
    assert cal["sharp"]["shin"]["brier"] == pytest.approx(0.34**2)
    assert cal["sharp"]["multiplicative"]["brier"] == pytest.approx(0.36**2)
    assert cal["sharp"]["power"]["kalshi_brier_same_markets"] == pytest.approx(0.0961)
    text = format_books(report)
    assert "Kickoff entry" in text and "Brier 0.0961" in text


def test_profitable_needs_30_games_and_the_whole_interval_above_zero() -> None:
    values = [1.0 + 0.1 * (i % 3) for i in range(29)]
    assert stats(values, [f"g{i}" for i in range(29)])["label"] == "too early (29 of 30 games)"
    values30 = [1.0 + 0.1 * (i % 3) for i in range(30)]
    assert stats(values30, [f"g{i}" for i in range(30)])["label"] == "profitable"
    spans = [(-1.0) ** i for i in range(30)]
    assert stats(spans, [f"g{i}" for i in range(30)])["label"].startswith("no verdict")
    assert stats([-v for v in values30], [f"g{i}" for i in range(30)])["label"] == "losing"


def test_buckets() -> None:
    assert [gap_bucket(x) for x in (-0.1, 0, 1.5, 2.99, 3, None)] == [
        "<0",
        "0-1c",
        "1-2c",
        "2-3c",
        "3c+",
        "unknown",
    ]
    assert [band10(Decimal(p)) for p in ("0", "0.099", "0.32", "0.999", "1")] == [
        "0-10c",
        "0-10c",
        "30-40c",
        "90-100c",
        "90-100c",
    ]


def test_dashboard_has_one_fake_books_section_and_writes_nothing(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    _fill(led)
    before = led.conn.total_changes
    page = render_dashboard(led, Settings(_env_file=None, paper_db_path=tmp_path / "p.sqlite"))  # type: ignore[call-arg]
    assert page.count("<summary>Fake books") == 1
    assert "Kickoff cash-out" in page and "__FAKE_BOOKS__" not in page
    assert led.conn.total_changes == before
    assert "<td>profitable</td>" not in books_html(books_report(led.conn))
