"""Two traders, leagues and groups (traders.py), the plain-words front page
(front_page.py) and the dashboard's diagnosing block. Display only."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from prediction_bot import cli
from prediction_bot.config import Settings
from prediction_bot.dashboard import render_dashboard
from prediction_bot.front_page import outcome_name, short_verdict
from prediction_bot.paper.ledger import Ledger
from prediction_bot.traders import (
    EDGE,
    GROUPS,
    LEAGUES,
    OTHER,
    SINCE,
    UNASSIGNED,
    UNDERDOG,
    format_traders,
    league_of,
    scoreboard,
    trader_of,
    verdict_text,
)

AFTER = SINCE + timedelta(days=2)


def _ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "paper.sqlite", Decimal("1000"))


def _fill(
    led: Ledger,
    ticker: str,
    price: str,
    *,
    side: str = "yes",
    at: datetime = AFTER,
    result: str | None = None,
    clv: str | None = None,
    count: str = "10",
    fee: str = "0.10",
) -> None:
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,"
        "clv_kalshi,clv_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            at.isoformat(),
            "sharp_lane",
            ticker,
            side,
            price,
            count,
            fee,
            "0.5",
            clv,
            None if clv is None else "ok",
        ),
    )
    if result is not None:
        led.conn.execute(
            "INSERT OR IGNORE INTO settlements VALUES (?,?,?,?)",
            (ticker, (at + timedelta(days=1)).isoformat(), result, "0"),
        )
    led.conn.commit()


# --- the split ------------------------------------------------------------------------


def test_a_fill_at_26c_is_underdog_and_at_27c_is_edge() -> None:
    assert trader_of(Decimal("0.26")) == UNDERDOG
    assert trader_of(Decimal("0.2699")) == UNDERDOG
    assert trader_of(Decimal("0.27")) == EDGE
    assert trader_of(Decimal("0.95")) == EDGE
    assert trader_of(None) == UNASSIGNED


def test_trader_totals_add_up_to_all_fills_since_the_start(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    _fill(led, "KXNFLGAME-26NOV20AB-A", "0.26", result="yes", clv="1.5")  # underdog, won
    _fill(led, "KXNFLGAME-26NOV20AB-B", "0.27", result="no", clv="-2")  # edge, lost
    _fill(led, "KXEPLGAME-26NOV21CD-C", "0.60")  # edge, open
    _fill(led, "KXEPLGAME-26NOV21CD-D", "abc")  # unreadable price: unassigned
    _fill(led, "KXNFLGAME-26NOV01OLD-A", "0.30", at=SINCE - timedelta(days=1), result="yes")
    # No-cash rows live in shadow_decisions and never count.
    led.conn.execute(
        "INSERT INTO shadow_decisions (created_at,window,strategy,ticker,side,would_trade,"
        "reason,price) VALUES (?,?,?,?,?,?,?,?)",
        (
            AFTER.isoformat(),
            "2-24h",
            "underdog_value",
            "KXNFLGAME-26NOV20AB-A",
            "yes",
            1,
            "underdog_lane_nocash",
            "0.20",
        ),
    )
    led.conn.commit()
    board = scoreboard(led.conn)
    t = board["traders"]
    assert set(t) == {UNDERDOG, EDGE, UNASSIGNED}
    total = board["all"]
    # Bets, money and wins add up; distinct games do not (both traders bet one game).
    for key in ("bets", "open", "settled", "wins", "graded_bets"):
        assert sum(t[k][key] for k in t) == total[key], key
    assert sum(t[k]["profit"] for k in t) == pytest.approx(total["profit"])
    assert total["bets"] == 4  # the fill before 2026-11-11 is out
    # Same arithmetic as Ledger.settle: 10 contracts, 26c, 10c fee, won: 10 - 2.6 - 0.1.
    assert t[UNDERDOG]["profit"] == pytest.approx(7.30)
    assert t[EDGE]["profit"] == pytest.approx(-2.80)
    assert t[UNDERDOG]["bankroll"] == pytest.approx(1007.30)
    assert t[UNDERDOG]["implied_wins"] == pytest.approx(0.26)
    assert t[EDGE]["open"] == 1 and t[UNASSIGNED]["bets"] == 1


# --- leagues ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("series", "league", "group"),
    [
        ("KXNFLGAME", "NFL", "NFL"),
        ("KXNCAAFGAME", "College football", "College football"),
        ("KXNCAAMBGAME", "College basketball", "College basketball"),
        ("KXNBAGAME", "NBA", OTHER),
        ("KXNHLGAME", "NHL", OTHER),
        ("KXMLBGAME", "MLB", OTHER),
        ("KXUFCFIGHT", "UFC", OTHER),
        ("KXEPLGAME", "Premier League", "Soccer"),
        ("KXLALIGAGAME", "La Liga", "Soccer"),
        ("KXLIGUE1GAME", "Ligue 1", "Soccer"),
        ("KXBUNDESLIGAGAME", "Bundesliga", "Soccer"),
        ("KXSERIEAGAME", "Serie A", "Soccer"),
        ("KXUCLGAME", "Champions League", "Soccer"),
        ("KXUELGAME", "Europa League", "Soccer"),
        ("KXUECLGAME", "Conference League", "Soccer"),
        ("KXMLSGAME", "MLS", "Soccer"),
        ("KXLIGAMXGAME", "Liga MX", "Soccer"),
        ("KXNEWSERIES", "KXNEWSERIES", OTHER),
    ],
)
def test_league_mapping(series: str, league: str, group: str) -> None:
    assert league_of(f"{series}-26NOV20AB-A") == (league, group)


def test_every_group_has_a_league_and_soccer_has_ten() -> None:
    groups = {g for _, g in LEAGUES.values()}
    assert groups == set(GROUPS)
    assert sum(1 for _, g in LEAGUES.values() if g == "Soccer") == 10


def test_league_rows_add_up_to_their_group_subtotal(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    for i, series in enumerate(
        ("KXEPLGAME", "KXEPLGAME", "KXUCLGAME", "KXMLSGAME", "KXNBAGAME", "KXNEWSERIES")
    ):
        _fill(
            led,
            f"{series}-26NOV2{i}G{i}-A",
            "0.40",
            result="yes" if i % 2 else "no",
            clv=str(i - 2),
        )
    board = scoreboard(led.conn)
    groups = {g["group"]: g for g in board["traders"][EDGE]["groups"]}
    assert set(groups) == {"Soccer", OTHER}
    assert [r["league"] for r in groups[OTHER]["leagues"]] == ["NBA", "KXNEWSERIES"]
    for g in groups.values():
        for key in ("bets", "open", "settled", "wins", "graded_games"):
            assert sum(r[key] for r in g["leagues"]) == g["subtotal"][key], key
        assert sum(r["profit"] for r in g["leagues"]) == pytest.approx(g["subtotal"]["profit"])
    text = format_traders(board)
    assert "KXNEWSERIES" in text and "Soccer (all)" in text


# --- verdict wording --------------------------------------------------------------------


def test_verdict_wording() -> None:
    assert verdict_text(29, [0.5, 2.0]) == "Too early to tell (29 of 30 games)"
    assert verdict_text(30, [-0.5, 2.0]) == "Too early to tell (30 games, range crosses zero)"
    assert verdict_text(30, [-2.0, -0.5]) == "Not working"
    assert verdict_text(30, [0.1, 2.0]) == "Working"
    assert short_verdict("Too early to tell (29 of 30 games)") == "Too early (29/30)"


def _graded(led: Ledger, games: int, base: float) -> None:
    for i in range(games):
        _fill(led, f"KXNFLGAME-26NOV2{i % 9}G{i:02d}-A", "0.40", clv=str(base + 0.1 * (i % 3)))


def test_the_card_verdict_follows_the_rule(tmp_path: Path) -> None:
    led = _ledger(tmp_path / "a")
    _graded(led, 29, -2.0)
    assert scoreboard(led.conn)["traders"][EDGE]["verdict"] == "Too early to tell (29 of 30 games)"
    led2 = _ledger(tmp_path / "b")
    _graded(led2, 30, -2.0)
    assert scoreboard(led2.conn)["traders"][EDGE]["verdict"] == "Not working"


# --- the page ---------------------------------------------------------------------------

# Every section heading the page had before this change (main's template).
OLD_HEADINGS = (
    "Right now",
    "Is it actually working?",
    "How much evidence is there?",
    "Measurement health",
    "Practice resting orders: fill rate and price drift after the fill",
    "How fresh is each data feed?",
    "Runs per day against the 48 scheduled slots",
    "Why candidates were rejected, per day",
    "Open bets",
    "Recent results",
    "Details",
    "Every bet, grouped by game outcome",
    "Accuracy, calibration and the luck test",
    "Closing-line value (did the price move our way before kickoff?)",
    "Closing-line evidence by cohort (pbot clv-report)",
    "Why bets were skipped, and data quality",
    "Underdog bets (sides priced 10¢ to 25¢)",
    "Sharp lane (sharp-backed bets at every price)",
    "Shadow tests (tracked, never traded)",
    "Injuries during the hold",
    "Credit cadence",
    "Lost credits (spent, never saved)",
    "Results by league",
    "Everything the bot considered",
)
JARGON = re.compile(r"\b(clv|maker|taker|cohort|shadow)\b", re.IGNORECASE)


def _page(tmp_path: Path) -> tuple[Ledger, str]:
    led = _ledger(tmp_path)
    _fill(led, "KXNFLGAME-26NOV20KCLV-LV", "0.30", result="yes", clv="1.0")
    _fill(led, "KXEPLGAME-26NOV21ARSCHE-ARS", "0.55")
    led.conn.execute(
        "INSERT INTO runs (ran_at,strategies,scanned,signals,filled,settled,cash,open_cost) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (datetime.now(timezone.utc).isoformat(), "x", 0, 0, 0, 0, "1000", "0"),
    )
    led.conn.commit()
    page = render_dashboard(led, Settings(_env_file=None, paper_db_path=tmp_path / "p"))  # type: ignore[call-arg]
    return led, page


def _sections(page: str) -> tuple[str, str]:
    """(front page, the diagnosing block)."""
    body = page[page.index("<main>") :]
    start = body.index('<details class="diagnose"')
    return body[:start], body[start : body.index("</main>")]


def test_every_old_heading_is_kept_inside_the_diagnosing_block(tmp_path: Path) -> None:
    _led, page = _page(tmp_path)
    front, diagnose = _sections(page)
    assert "<summary>Details for diagnosing the bot</summary>" in diagnose
    assert '<details class="diagnose" id="diagnose">' in diagnose  # collapsed: no `open`
    for heading in OLD_HEADINGS:
        assert re.search(rf"<(h2|h3|summary)[^>]*>{re.escape(heading)}</", diagnose), heading
    # Moved up, not removed.
    assert "<h2>Account value over time</h2>" in front and 'id="equity"' in front
    order = [
        diagnose.index(f">{h}<")
        for h in ("Right now", "Is it actually working?", "Measurement health", "Details")
    ]
    assert order == sorted(order)


def test_front_page_is_plain_words_and_in_the_right_order(tmp_path: Path) -> None:
    _led, page = _page(tmp_path)
    front, _ = _sections(page)
    visible = re.sub(r"<[^>]+>", " ", front)
    assert not JARGON.search(visible), JARGON.search(visible)
    assert "KXNFLGAME" not in visible and "KXEPLGAME" not in visible
    marks = [
        front.index(x)
        for x in (
            'id="front"',
            'id="equity"',
            'id="traders"',
            'id="frontopen"',
            'id="frontresults"',
        )
    ]
    assert marks == sorted(marks)
    assert "Las Vegas Raiders to win" in front and "Arsenal to win" in front
    assert "Price moved after we bought" in front
    assert "Above zero means the bot bought at a good price." in front
    assert "+$6.90" in front  # 10 contracts at 30c, 10c fee, won
    assert "Last run:" in page[: page.index("<main>")]


def test_outcome_names() -> None:
    assert outcome_name("KXNFLGAME-26NOV20KCLV-LV", "yes") == "Las Vegas Raiders to win"
    assert outcome_name("KXNFLGAME-26NOV20KCLV-LV", "no") == "Las Vegas Raiders not to win"
    assert outcome_name("KXEPLGAME-26NOV21ARSCHE-TIE", "yes") == "Draw"
    assert outcome_name("KXNEWSERIES-26NOV21AB-A", "yes") == "KXNEWSERIES-26NOV21AB-A"


def _dump(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def test_rendering_and_pbot_traders_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row of every table is the same afterwards. (Opening a Ledger already bumps
    the SQLite file header, as it does on main, so content is compared, not bytes.)"""
    led, _page_html = _page(tmp_path)
    led.conn.close()
    db = tmp_path / "paper.sqlite"
    Ledger(db, Decimal("1000")).conn.close()  # schema settled
    before = _dump(db)
    led2 = Ledger(db, Decimal("1000"))
    changes = led2.conn.total_changes
    render_dashboard(led2, Settings(_env_file=None, paper_db_path=db))  # type: ignore[call-arg]
    assert led2.conn.total_changes == changes
    led2.conn.close()
    assert _dump(db) == before
    monkeypatch.setattr(
        cli,
        "_settings",
        lambda: Settings(_env_file=None, paper_db_path=db),  # type: ignore[call-arg]
    )
    result = CliRunner().invoke(cli.app, ["traders"])
    assert result.exit_code == 0, result.output
    assert "Underdog trader" in result.output and "Edge trader" in result.output
    assert _dump(db) == before
