"""Per-league cash switch and per-trader limits (cohort_switch.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from prediction_bot.clv import record_clv
from prediction_bot.cohort_switch import (
    BLOCK_BUDGET,
    BLOCK_DAILY,
    BLOCK_REJECTED,
    CycleGate,
    cash_label,
    cash_state,
    parse_force,
    refresh,
    switched_off,
    verdicts,
)
from prediction_bot.config import Settings
from prediction_bot.dashboard import render_dashboard
from prediction_bot.engine import Engine
from prediction_bot.paper.ledger import Ledger
from prediction_bot.traders import EDGE, SINCE, UNDERDOG
from tests.betting_proof import _candidate, _NoCandles, _SharpFeed, dumps, run_scenario
from tests.test_sportsbook_v2 import (
    FakeOdds,
    FakeV3Kalshi,
    SportsbookV3Strategy,
    fixed_clock,
    v3_markets,
    v3_odds_event,
)
from tests.test_underdog_lane import engine_for, lane_settings, odds_event, wide_book

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
GOLDEN = Path(__file__).parent / "fixtures" / "betting_proof_golden.json"


def settings(tmp_path: Path, **kw: Any) -> Settings:
    values: dict[str, Any] = dict(
        paper_db_path=tmp_path / "paper.sqlite", rules_version="v3", sharp_lane="paper"
    )
    values.update(kw)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def graded_fills(
    led: Ledger,
    n: int,
    *,
    centre: float,
    series: str = "KXNFLGAME",
    price: str = "0.50",
    spread: float = 0.5,
) -> None:
    for i in range(n):
        led.conn.execute(
            "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,"
            "clv_kalshi,clv_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                (SINCE + timedelta(days=1)).isoformat(),
                "sharp_lane",
                f"{series}-26NOV{20 + i % 9}G{i:03d}-A",
                "yes",
                price,
                "10",
                "0.1",
                "0.5",
                str(centre + (spread if i % 2 else -spread)),
                "ok",
            ),
        )
    led.conn.commit()


def off(led: Ledger, trader: str = EDGE, group: str = "NFL") -> None:
    refresh(led.conn, NOW)  # creates the table
    led.conn.execute(
        "INSERT INTO cohort_switch VALUES (?,?,?,?,?,?,?,?)",
        (trader, group, "off", NOW.isoformat(), 30, "-2.0", "-3.0", "-1.0"),
    )
    led.conn.commit()


# --- verdicts -------------------------------------------------------------------------


def test_29_games_below_zero_is_not_switched_30_is_and_spanning_40_is_not(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "a.sqlite", Decimal("1000"))
    graded_fills(led, 29, centre=-2.0)
    assert refresh(led.conn, NOW) == [] and switched_off(led.conn) == {}
    graded_fills(led, 1, centre=-2.0, series="KXNFLGAME")  # a 30th game (new ticker)
    led.conn.execute(
        "UPDATE fills SET ticker='KXNFLGAME-26NOV30G999-A' WHERE id=(SELECT MAX(id) FROM fills)"
    )
    led.conn.commit()
    assert refresh(led.conn, NOW) == [(EDGE, "NFL")]
    state = switched_off(led.conn)[(EDGE, "NFL")]
    assert state["games"] == 30 and float(state["hi"]) < 0
    spanning = Ledger(tmp_path / "b.sqlite", Decimal("1000"))
    graded_fills(spanning, 40, centre=0.0, spread=3.0)
    assert verdicts(spanning.conn)[(EDGE, "NFL")]["games"] == 40
    assert refresh(spanning.conn, NOW) == []


def test_a_rejected_cohort_stays_off_when_grades_drift_back(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "a.sqlite", Decimal("1000"))
    graded_fills(led, 30, centre=-2.0)
    refresh(led.conn, NOW)
    led.conn.execute("UPDATE fills SET clv_kalshi='5.0'")
    led.conn.commit()
    assert verdicts(led.conn)[(EDGE, "NFL")]["verdict"] == "supported"
    refresh(led.conn, NOW + timedelta(days=1))
    assert (EDGE, "NFL") in switched_off(led.conn)


def test_verdicts_ignore_no_cash_rows_and_looks(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "a.sqlite", Decimal("1000"))
    for i in range(40):
        for reason, tags in (
            ("cohort_nocash", "no_cash,cohort_nocash"),
            ("net_edge", None),
            ("underdog_lane_nocash", "no_cash"),
        ):
            led.conn.execute(
                "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,"
                "side,would_trade,reason,price,clv_kalshi,clv_status,tags) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    (SINCE + timedelta(days=1)).isoformat(),
                    "v3",
                    "2-24h",
                    "sportsbook_v3",
                    f"KXNFLGAME-26NOV2{i % 9}G{i:03d}-A",
                    "yes",
                    1,
                    reason,
                    "0.20",
                    "-5",
                    "ok",
                    tags,
                ),
            )
    led.conn.commit()
    assert all(v["games"] == 0 for v in verdicts(led.conn).values())
    assert refresh(led.conn, NOW) == []


# --- the switch on entries ----------------------------------------------------------------


def _soccer_candidate() -> Any:
    c = _candidate("KXEPLGAME-26DEC01ARSCHE", "0.56", "0.48", "0.52")
    return c


def test_a_rejected_cohort_moves_no_cash_and_the_other_cohort_is_unchanged(
    tmp_path: Path,
) -> None:
    s = settings(tmp_path, cohort_switch="auto")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    off(led, EDGE, "NFL")
    nfl = _candidate("KXNFLGAME-26DEC01AAABBB", "0.56", "0.48", "0.52")
    epl = _soccer_candidate()
    result = Engine(s, _NoCandles(), [_SharpFeed([nfl, epl])], led, clock=lambda: NOW).run_cycle(  # type: ignore[arg-type,list-item]
        []
    )
    fills = led.conn.execute("SELECT ticker,price,count,fee FROM fills").fetchall()
    assert [f[0] for f in fills] == [epl.ticker]
    cost = sum(Decimal(p) * Decimal(n) + Decimal(fee) for _t, p, n, fee in fills)
    assert led.cash == Decimal("1000") - cost
    assert [p.ticker for p in led.positions()] == [epl.ticker]
    [row] = led.conn.execute(
        "SELECT ticker,price,would_trade,tags FROM shadow_decisions WHERE reason='cohort_nocash'"
    ).fetchall()
    assert row[:3] == (nfl.ticker, "0.52", 1)  # same pick, same price (bought at the ask)
    assert {"no_cash", "cohort_nocash", "sharp_lane"} <= set(row[3].split(","))
    assert led.conn.execute(
        "SELECT COUNT(*) FROM blocks WHERE reason=? AND ticker=?", (BLOCK_REJECTED, nfl.ticker)
    ).fetchone() == (1,)
    assert result.sharp_lane is not None and result.sharp_lane.nocash == 1
    assert [sig.ticker for sig in result.acted] == [epl.ticker]
    # No re-entry: the game is held without cash.
    Engine(s, _NoCandles(), [_SharpFeed([nfl])], led, clock=lambda: NOW).run_cycle([])  # type: ignore[arg-type,list-item]
    assert led.conn.execute(
        "SELECT COUNT(*) FROM shadow_decisions WHERE reason='cohort_nocash'"
    ).fetchone() == (1,)


def test_the_no_cash_entry_is_graded_like_any_other_row(tmp_path: Path) -> None:
    s = settings(tmp_path, cohort_switch="auto")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    off(led, EDGE, "NFL")
    nfl = _candidate("KXNFLGAME-26DEC01AAABBB", "0.56", "0.48", "0.52")
    Engine(s, _NoCandles(), [_SharpFeed([nfl])], led, clock=lambda: NOW).run_cycle([])  # type: ignore[arg-type,list-item]
    commence = nfl.commence_time

    class Close:
        def get_candlesticks(self, *_a: object, **_k: object) -> list[dict[str, Any]]:
            return [
                {
                    "end_period_ts": int((commence - timedelta(minutes=5)).timestamp()),
                    "yes_bid": {"close_dollars": "0.54"},
                    "yes_ask": {"close_dollars": "0.56"},
                }
            ]

    assert record_clv(led, Close(), now=commence + timedelta(hours=1)) == 1  # type: ignore[arg-type]
    [(clv,)] = led.conn.execute(
        "SELECT clv_kalshi FROM shadow_decisions WHERE reason='cohort_nocash'"
    ).fetchall()
    assert Decimal(clv) == Decimal("3")  # mid 55c against a 52c entry


def test_a_resting_order_of_a_rejected_cohort_fills_without_cash(tmp_path: Path) -> None:
    s = settings(tmp_path, cohort_switch="auto")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    off(led, EDGE, "NFL")
    nfl = _candidate("KXNFLGAME-26DEC01AAABBB", "0.53", "0.48", "0.52")  # rests at 49c
    Engine(s, _NoCandles(), [_SharpFeed([nfl])], led, clock=lambda: NOW).run_cycle([])  # type: ignore[arg-type,list-item]
    [(oid, tags)] = led.conn.execute("SELECT id,tags FROM paper_orders").fetchall()
    assert {"no_cash", "cohort_nocash"} <= set(tags.split(","))
    assert led.available_cash(include_v3=True) == 1000 and led.sharp_lane_open_cost() == 0
    assert led.fill_paper_order(oid, NOW + timedelta(minutes=10))
    assert led.conn.execute("SELECT COUNT(*) FROM fills").fetchone() == (0,)
    assert led.conn.execute(
        "SELECT reason,price FROM shadow_decisions WHERE reason='cohort_nocash'"
    ).fetchall() == [("cohort_nocash", "0.49")]
    assert led.cash == 1000


def test_strict_v3_entry_of_a_rejected_cohort_is_booked_without_cash(tmp_path: Path) -> None:
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        rules_version="v3",
        paper_db_path=tmp_path / "p.sqlite",
        cohort_switch="auto",
    )
    s.max_gross_edge = Decimal("0.20")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    off(led, EDGE, "NFL")  # MIA at 56c: Edge trader, NFL

    def cycle() -> Any:
        strategy = SportsbookV3Strategy(
            s,
            FakeOdds([v3_odds_event(miami_probability=Decimal("0.60"))]),
            kalshi_client=FakeV3Kalshi(),
            ledger=led,
            clock=fixed_clock("2026-10-22T10:00:00Z"),
        )
        return Engine(
            s,
            FakeV3Kalshi(),
            [strategy],
            led,  # type: ignore[arg-type]
            clock=fixed_clock("2026-10-22T10:00:00Z"),
        ).run_cycle(v3_markets())

    result = cycle()
    assert result.acted == [] and led.cash == 1000
    assert led.conn.execute("SELECT COUNT(*) FROM fills").fetchone() == (0,)
    rows = led.conn.execute(
        "SELECT ticker,price,rules_version FROM shadow_decisions WHERE reason='cohort_nocash'"
    ).fetchall()
    assert rows == [("KXNFLGAME-26OCT25MIAMIN-MIA", "0.56", "v3")]
    cycle()  # the same signal again books nothing new
    assert led.conn.execute(
        "SELECT COUNT(*) FROM shadow_decisions WHERE reason='cohort_nocash'"
    ).fetchone() == (1,)


def test_old_lane_pick_of_a_rejected_cohort_uses_the_lanes_no_cash_path(tmp_path: Path) -> None:
    s = lane_settings(tmp_path, cohort_switch="auto")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    off(led, UNDERDOG, "NFL")
    result = engine_for(s, led, [odds_event()]).run_cycle(wide_book())
    [(tags,)] = led.conn.execute("SELECT tags FROM paper_orders").fetchall()
    assert set(tags.split(",")) == {"maker", "no_cash", "cohort_nocash", "underdog_lane"}
    assert result.lane is not None and result.lane.nocash == 1
    assert result.orders_placed == [] and led.available_cash(include_v3=True) == 1000
    assert led.underdog_lane_open_cost() == 0


def test_force_cash_restores_only_the_named_cohort(tmp_path: Path) -> None:
    assert parse_force(["underdog:soccer", "Edge:NFL", "edge:college_football", "x:nfl"]) == {
        (UNDERDOG, "Soccer"),
        (EDGE, "NFL"),
        (EDGE, "College football"),
    }
    s = settings(tmp_path, cohort_switch="auto", cohort_force_cash=["edge:nfl"])
    led = Ledger(s.paper_db_path, Decimal("1000"))
    off(led, EDGE, "NFL")
    off_soccer = ("edge", "Soccer")
    led.conn.execute(
        "INSERT INTO cohort_switch VALUES (?,?,?,?,?,?,?,?)",
        (*off_soccer, "off", NOW.isoformat(), 31, "-1.5", "-2.5", "-0.5"),
    )
    led.conn.commit()
    nfl = _candidate("KXNFLGAME-26DEC01AAABBB", "0.56", "0.48", "0.52")
    epl = _soccer_candidate()
    Engine(s, _NoCandles(), [_SharpFeed([nfl, epl])], led, clock=lambda: NOW).run_cycle([])  # type: ignore[arg-type,list-item]
    assert [t for (t,) in led.conn.execute("SELECT ticker FROM fills")] == [nfl.ticker]
    assert [
        t
        for (t,) in led.conn.execute(
            "SELECT ticker FROM shadow_decisions WHERE reason='cohort_nocash'"
        )
    ] == [epl.ticker]
    assert cash_label(cash_state(led.conn, s, EDGE, "NFL")) == "Forced on"
    assert cash_label(cash_state(led.conn, s, EDGE, "Soccer")).startswith(
        "Off since 2026-11-25 (rejected: 31 games, grade -1.5¢)"
    )
    assert cash_label(cash_state(led.conn, s, UNDERDOG, "NFL")) == "On"


def test_switch_off_and_auto_with_nothing_rejected_are_byte_identical(tmp_path: Path) -> None:
    import tests.betting_proof as proof

    assert dumps(run_scenario(tmp_path / "off.sqlite")) == GOLDEN.read_text()
    original = proof._settings
    try:
        proof._settings = lambda path, **kw: original(path, cohort_switch="auto", **kw)  # type: ignore[assignment]
        assert dumps(run_scenario(tmp_path / "auto.sqlite")) == GOLDEN.read_text()
    finally:
        proof._settings = original  # type: ignore[assignment]


def test_live_mode_never_builds_a_gate(tmp_path: Path) -> None:
    s = settings(tmp_path, cohort_switch="auto", mode="live")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    engine = Engine(s, _NoCandles(), [], led, clock=lambda: NOW)  # type: ignore[arg-type]
    engine.run_cycle([])
    assert engine._gate is None


# --- per-trader limits ------------------------------------------------------------------


def _settled_loss(led: Ledger, price: str, ticker: str, at: datetime) -> None:
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ((SINCE + timedelta(days=1)).isoformat(), "s", ticker, "yes", price, "300", "0", "0.5"),
    )
    led.conn.execute(
        "INSERT INTO settlements VALUES (?,?,?,?)", (ticker, at.isoformat(), "no", "0")
    )
    led.conn.commit()


def test_one_trader_tripping_does_not_block_the_other(tmp_path: Path) -> None:
    s = settings(tmp_path)
    led = Ledger(s.paper_db_path, Decimal("1000"))
    # The Underdog trader lost 300 x 20c = $60 today; the Edge trader nothing.
    _settled_loss(led, "0.20", "KXNFLGAME-26NOV24ZZZYYY-ZZZ", NOW - timedelta(hours=2))
    # A loss yesterday does not count today.
    _settled_loss(led, "0.40", "KXNFLGAME-26NOV23XXXWWW-XXX", NOW - timedelta(days=1))
    gate = CycleGate.start(s, led, NOW)
    stop = gate.trader_block("KXNFLGAME-26DEC01AAABBB-AAA", Decimal("0.20"), Decimal("5"))
    assert stop is not None and stop[0] == BLOCK_DAILY
    assert gate.trader_block("KXNFLGAME-26DEC01AAABBB-AAA", Decimal("0.52"), Decimal("5")) is None
    # Tripped for the rest of the cycle.
    again = gate.trader_block("KXEPLGAME-26DEC01AB-A", Decimal("0.15"), Decimal("1"))
    assert again is not None and again[0] == BLOCK_DAILY


def test_the_trader_budget_counts_every_lane_of_that_trader(tmp_path: Path) -> None:
    s = settings(tmp_path, trader_max_open_fraction=Decimal("0.05"))
    led = Ledger(s.paper_db_path, Decimal("1000"))
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            (SINCE + timedelta(days=1)).isoformat(),
            "underdog_value",
            "KXNFLGAME-26DEC02OPEN-A",
            "yes",
            "0.20",
            "200",
            "0",
            "0.25",
        ),
    )  # $40 open for the Underdog trader (no cash moved here, so bankroll stays $1,000)
    led.conn.commit()
    gate = CycleGate.start(s, led, NOW)
    stop = gate.trader_block("KXNFLGAME-26DEC01AB-A", Decimal("0.15"), Decimal("20"))
    assert stop is not None and stop[0] == BLOCK_BUDGET
    assert gate.trader_block("KXNFLGAME-26DEC01AB-B", Decimal("0.60"), Decimal("20")) is None


def test_a_tripped_trader_blocks_the_sharp_lane_entry_with_a_block_row(tmp_path: Path) -> None:
    s = settings(tmp_path, trader_max_open_fraction=Decimal("0.001"))
    led = Ledger(s.paper_db_path, Decimal("1000"))
    nfl = _candidate("KXNFLGAME-26DEC01AAABBB", "0.56", "0.48", "0.52")
    Engine(s, _NoCandles(), [_SharpFeed([nfl])], led, clock=lambda: NOW).run_cycle([])  # type: ignore[arg-type,list-item]
    assert led.conn.execute("SELECT COUNT(*) FROM fills").fetchone() == (0,)
    assert led.conn.execute(
        "SELECT reason FROM blocks WHERE ticker=?", (nfl.ticker,)
    ).fetchall() == [(BLOCK_BUDGET,)]


# --- dashboard --------------------------------------------------------------------------


def test_the_cash_column_and_the_since_switched_off_line(tmp_path: Path) -> None:
    s = settings(tmp_path, cohort_switch="auto")
    led = Ledger(s.paper_db_path, Decimal("1000"))
    graded_fills(led, 3, centre=-1.0)
    off(led, EDGE, "NFL")
    page = render_dashboard(led, s)
    front = page[: page.index('<details class="diagnose"')]
    assert "<span>Cash</span>" in front
    assert "Off since 2026-11-25 (rejected: 30 games, grade -2.0¢)" in front
    assert "NFL, since switched off: 0 games" in front
