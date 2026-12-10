"""Data plan: settings versions on every run and bet, and the go-live checklist."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from prediction_bot import settings_versions as sv
from prediction_bot.clv_report import _Schedule, clv_report, format_report
from prediction_bot.config import Settings
from prediction_bot.dashboard import render_dashboard
from prediction_bot.golive import NOT_WORKING, READY, evaluate, golive_table
from prediction_bot.paper.ledger import Ledger
from prediction_bot.traders import EDGE, SINCE, UNDERDOG, Bet, scoreboard
from tests.betting_proof import run_scenario

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


# --- the betting settings dict ------------------------------------------------------------


def test_every_setting_is_classified_and_no_secret_is_betting() -> None:
    fields = set(Settings.model_fields)
    assert fields - sv.BETTING - sv.NOT_BETTING == set(), "classify new settings"
    assert set() == sv.BETTING & sv.NOT_BETTING
    assert sv.SECRETS <= sv.NOT_BETTING
    values = sv.betting_settings(settings())
    assert list(values) == sorted(values)
    for key in (
        "rules_version",
        "min_edge",
        "v2_min_net_edge",
        "entry_window_min_hours",
        "entry_window_max_hours",
        "v3_devig_method",
        "v3_allow_soft_reference",
        "v2_disabled_sports",
        "underdog_lane",
        "underdog_lane_ttl_minutes",
        "underdog_lane_max_daily_loss",
        "sharp_lane",
        "sharp_lane_bands",
        "sharp_lane_take_edge",
        "sharp_lane_min_edge",
        "sharp_lane_ttl_minutes",
        "sharp_lane_order_notional",
        "sharp_lane_max_open_fraction",
        "sizing_mode",
        "max_order_notional",
    ):
        assert key in values, key


def test_a_betting_change_changes_the_id_and_a_non_betting_change_does_not() -> None:
    base = sv.version_id(sv.betting_settings(settings()))
    assert sv.version_id(sv.betting_settings(settings(v2_min_net_edge="0.003"))) != base
    assert sv.version_id(sv.betting_settings(settings(sharp_lane_ttl_minutes=1440))) != base
    assert sv.version_id(sv.betting_settings(settings(paper_db_path="x/y.sqlite"))) == base
    assert sv.version_id(sv.betting_settings(settings(odds_entry_share=0.85))) == base
    assert sv.version_id(sv.betting_settings(settings(odds_trigger_daily_cap=9))) == base
    assert sv.version_id(sv.betting_settings(settings(results_sync_max_batches=3))) == base


def test_the_diff_line_names_the_key_and_both_values(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "p.sqlite", Decimal("1000"))
    first = sv.record(led.conn, settings(v2_min_net_edge="0.005"), NOW)
    second = sv.record(led.conn, settings(v2_min_net_edge="0.003"), NOW + timedelta(hours=1))
    known = sv.versions(led.conn)
    assert known[first]["diff"] == "first version"
    assert known[second]["diff"] == "v2_min_net_edge 0.005 -> 0.003"
    # The same settings again only move last_seen.
    assert (
        sv.record(led.conn, settings(v2_min_net_edge="0.003"), NOW + timedelta(hours=2)) == second
    )
    assert sv.versions(led.conn)[second]["last_seen"] == (NOW + timedelta(hours=2)).isoformat()
    assert len(sv.versions(led.conn)) == 2


def test_no_secret_is_ever_stored(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "p.sqlite", Decimal("1000"))
    secret = settings(
        kalshi_api_key_id="KEYID-123",
        kalshi_private_key_pem="-----BEGIN PRIVATE KEY----- SECRET",
        odds_api_key="ODDS-SECRET-456",
    )
    sv.record(led.conn, secret, NOW)
    stored = " ".join(
        str(v) for row in led.conn.execute("SELECT * FROM settings_versions") for v in row
    )
    for needle in ("KEYID-123", "SECRET", "ODDS-SECRET-456", "private_key", "api_key"):
        assert needle not in stored


# --- stamping ------------------------------------------------------------------------------


def test_new_rows_carry_the_current_id_and_old_rows_read_before_versions(tmp_path: Path) -> None:
    path = tmp_path / "p.sqlite"
    led = Ledger(path, Decimal("1000"))
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob) "
        "VALUES ('2026-11-20T00:00:00+00:00','s','KXNFLGAME-26NOV20AB-A','yes','0.4','1','0','0.5')"
    )
    led.conn.commit()
    vid = sv.record(led.conn, settings(), NOW)
    led.record_run(["x"], 0, 0, 0, 0)
    led.conn.close()
    run_scenario(path)  # strict v3, sharp lane and underdog lane through the engine
    conn = sqlite3.connect(path)
    for table in sv.STAMPED:
        rows = conn.execute(f"SELECT settings_version FROM {table}").fetchall()
        new = [r[0] for r in rows if r[0] is not None]
        assert new and set(new) == {vid}, table
    old = conn.execute("SELECT settings_version FROM fills ORDER BY id LIMIT 1").fetchone()
    assert old == (None,) and sv.label(old[0]) == sv.BEFORE


# --- report filters ------------------------------------------------------------------------


def _fill(conn: sqlite3.Connection, ticker: str, price: str, version: str | None) -> None:
    conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,"
        "clv_kalshi,clv_kalshi_bid,clv_status,settings_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            (SINCE + timedelta(days=1)).isoformat(),
            "sharp_lane",
            ticker,
            "yes",
            price,
            "10",
            "0.1",
            "0.5",
            "1.0",
            "0.5",
            "ok",
            version,
        ),
    )
    conn.commit()


def test_reports_filter_by_settings_version_and_say_what_they_cover(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "p.sqlite", Decimal("1000"))
    _fill(led.conn, "KXNFLGAME-26NOV20AB-A", "0.20", None)
    _fill(led.conn, "KXNFLGAME-26NOV21CD-C", "0.40", "abc")
    _fill(led.conn, "KXNFLGAME-26NOV22EF-E", "0.50", "abc")
    all_rows = clv_report(led.conn)["cohorts"]["fills"]
    assert all_rows["rows"] == 3 and all_rows["versions"] == {"abc": 2, sv.BEFORE: 1}
    only = clv_report(led.conn, settings_version="abc")
    assert only["cohorts"]["fills"]["rows"] == 2 and only["settings_version"] == "abc"
    assert "Settings version: abc" in format_report(only)
    before = clv_report(led.conn, settings_version=sv.BEFORE)["cohorts"]["fills"]
    assert before["rows"] == 1
    board = scoreboard(led.conn)
    assert board["versions"] == {"abc": 2, sv.BEFORE: 1}
    board_abc = scoreboard(led.conn, settings_version="abc")
    assert board_abc["all"]["bets"] == 2 and board_abc["traders"][EDGE]["bets"] == 2
    assert sv.coverage_line(board["versions"]) == "Covers: before versions 1 bets; abc 2 bets."
    # `current` resolves to the version the last run recorded.
    vid = sv.record(led.conn, settings(), NOW)
    assert sv.resolve(led.conn, "current", None) == vid
    assert sv.resolve(led.conn, "all", None) is None


# --- go-live -------------------------------------------------------------------------------


def _bet(
    i: int, clv: float, *, version: str = "cur", won: bool | None = None, price: str = "0.50"
) -> Bet:
    return Bet(
        id=i,
        created_at=SINCE + timedelta(days=1),
        strategy="sharp_lane",
        ticker=f"KXNFLGAME-26NOV2{i % 9}G{i:03d}-A",
        side="yes",
        price=Decimal(price),
        count=Decimal(10),
        fee=Decimal("0.1"),
        tags=("taker",),
        commence=None,
        clv_kalshi=clv,
        result=None if won is None else ("yes" if won else "no"),
        settled_at=None,
        trader=EDGE,
        league="NFL",
        group="NFL",
        settings_version=version,
    )


KNOWN = {
    "cur": {"settings": {"a": 1}},
    "old_lane": {"settings": {"a": 1, "underdog_lane": "x"}},
    "old_edge": {"settings": {"a": 2}},
}


def _eval(bets: list[Bet], trader: str = EDGE, **kw: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(
        current="cur",
        known=KNOWN,
        schedule=_Schedule({}),
        min_games=100,
        min_settled=60,
        switched_off=False,
    )
    args.update(kw)
    return evaluate(bets, trader, **args)


def _spread(i: int, centre: float) -> float:
    return centre + (0.5 if i % 2 else -0.5)


def test_go_live_rows() -> None:
    # Taker fee at 50c is 1.75c, so a +3c move nets about +1.25c.
    ready = [_bet(i, _spread(i, 3.0), won=i % 2 == 0) for i in range(100)]
    assert _eval(ready)["status"] == READY
    assert _eval(ready[:99])["status"] == "Not yet"
    assert _eval(ready[:99])["checks"]["games"]["text"] == "99 of 100 games"
    spanning = [_bet(i, 1.75 + (20.0 if i % 2 else -20.0), won=i % 2 == 0) for i in range(100)]
    row = _eval(spanning)
    assert row["status"] == "Not yet" and not row["checks"]["range"]["ok"]
    assert row["checks"]["range"]["text"].startswith("range -")
    below = [_bet(i, _spread(i, -3.0), won=i % 2 == 0) for i in range(100)]
    assert _eval(below)["status"] == NOT_WORKING
    # Too few settled bets, or fewer wins than the prices implied, is not ready.
    assert _eval([_bet(i, _spread(i, 3.0), won=i < 40) for i in range(100)])["status"] != READY
    few = [_bet(i, _spread(i, 3.0), won=(i % 2 == 0) if i < 59 else None) for i in range(100)]
    assert not _eval(few)["checks"]["settled"]["ok"]


def test_go_live_settings_item() -> None:
    mixed = [
        _bet(i, _spread(i, 3.0), won=i % 2 == 0, version="old_lane" if i < 10 else "cur")
        for i in range(100)
    ]
    edge = _eval(mixed, EDGE)
    assert edge["status"] == READY and "do not touch" in edge["checks"]["settings"]["text"]
    assert not _eval(mixed, UNDERDOG)["checks"]["settings"]["ok"]
    touched = [
        _bet(i, _spread(i, 3.0), won=i % 2 == 0, version="old_edge" if i < 10 else "cur")
        for i in range(100)
    ]
    assert not _eval(touched)["checks"]["settings"]["ok"]
    before = [_bet(i, _spread(i, 3.0), won=i % 2 == 0, version=sv.BEFORE) for i in range(100)]
    row = _eval(before)
    assert row["status"] == "Not yet" and "before versions" in row["checks"]["settings"]["text"]
    assert _eval(ready_bets(), switched_off=True)["status"] == "Not yet"


def ready_bets() -> list[Bet]:
    return [_bet(i, _spread(i, 3.0), won=i % 2 == 0) for i in range(100)]


def test_go_live_section_on_the_page_writes_nothing(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "p.sqlite", Decimal("1000"))
    _fill(led.conn, "KXNFLGAME-26NOV20AB-A", "0.40", None)
    s = settings(paper_db_path=tmp_path / "p.sqlite")
    table = golive_table(led.conn, s)
    assert table["headline"] == "Nothing is ready yet."
    dump = list(led.conn.iterdump())
    changes = led.conn.total_changes
    page = render_dashboard(led, s)
    assert led.conn.total_changes == changes and list(led.conn.iterdump()) == dump
    front = page[: page.index('<details class="diagnose"')]
    assert "Is anything ready for real money?" in front
    assert "live trading stays off" in front and "PBOT_GOLIVE_MIN_GAMES=100" in front
    assert front.index('id="frontopen"') < front.index('id="traders"') < front.index('id="golive"')
    assert '<details class="golivebox">' in front  # collapsed, headline still visible
    assert "SETTINGS_HISTORY.md" in front
    assert json.loads(json.dumps(table))  # serialisable
    assert s.golive_min_games == 100 and s.golive_min_settled == 60


def test_record_twice_keeps_one_current(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "p.sqlite", Decimal("1000"))
    sv.record(led.conn, settings(), NOW)
    sv.record(led.conn, settings(min_edge="0.05"), NOW)
    assert led.conn.execute("SELECT COUNT(*) FROM settings_current").fetchone() == (1,)
