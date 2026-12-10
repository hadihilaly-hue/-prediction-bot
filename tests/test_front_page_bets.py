"""The front page's bet tables: how many contracts, at what price, what each bet cost,
what it pays and the profit if it wins, the totals, and the results. Display only."""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from prediction_bot.config import Settings
from prediction_bot.dashboard import render_dashboard
from prediction_bot.front_page import (
    _score_attrs,
    bought,
    open_totals,
    payout_if_win,
    price_cents,
    profit_if_win,
)
from prediction_bot.models import OutcomeSide
from prediction_bot.paper.ledger import Ledger
from prediction_bot.traders import SINCE, Bet, load_bets

AFTER = SINCE + timedelta(days=2)


def _fill(
    led: Ledger,
    ticker: str,
    price: str,
    count: str,
    fee: str,
    *,
    side: str = "yes",
    result: str | None = None,
) -> None:
    led.conn.execute(
        "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (AFTER.isoformat(), "sharp_lane", ticker, side, price, count, fee, "0.5"),
    )
    if result is not None:
        led.conn.execute(
            "INSERT OR IGNORE INTO settlements VALUES (?,?,?,?)",
            (ticker, (AFTER + timedelta(days=1)).isoformat(), result, "0"),
        )
    led.conn.commit()


def _page(led: Ledger, tmp_path: Path) -> str:
    led.conn.execute(
        "INSERT INTO runs (ran_at,strategies,scanned,signals,filled,settled,cash,open_cost) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (datetime.now(timezone.utc).isoformat(), "x", 0, 0, 0, 0, "1000", "0"),
    )
    led.conn.commit()
    return render_dashboard(led, Settings(_env_file=None, paper_db_path=tmp_path / "p"))  # type: ignore[call-arg]


def _section(page: str, sid: str) -> str:
    start = page.index(f'id="{sid}"')
    return page[start : page.index("</section>", start)]


def _visible(fragment: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment))


def test_per_bet_numbers() -> None:
    led = Ledger(Path(":memory:"), Decimal("1000"))
    _fill(led, "KXEPLGAME-26NOV21ARSCHE-ARS", "0.55", "10", "0.10")
    (bet,) = load_bets(led.conn)
    assert bought(bet) == "10 at 55¢"
    assert bet.cost == Decimal("5.60")  # 10 x 55c + 10c fee
    assert payout_if_win(bet) == Decimal("10")  # $1 per contract
    assert profit_if_win(bet) == Decimal("4.40")
    assert price_cents(Decimal("0.385")) == "38.5¢"


def test_profit_if_win_matches_the_ledgers_own_settlement() -> None:
    """The page's 'profit if it wins' is exactly what Ledger.settle books on a win."""
    led = Ledger(Path(":memory:"), Decimal("1000"))
    _fill(led, "KXNFLGAME-26NOV20KCLV-LV", "0.37", "27", "0.43")
    _fill(led, "KXNFLGAME-26NOV20KCLV-KC", "0.62", "16", "0.31")
    expected = {b.ticker: profit_if_win(b) for b in load_bets(led.conn)}
    assert (
        led.settle("KXNFLGAME-26NOV20KCLV-LV", OutcomeSide.yes)
        == expected["KXNFLGAME-26NOV20KCLV-LV"]
    )
    lost = led.settle("KXNFLGAME-26NOV20KCLV-KC", OutcomeSide.no)
    (kc,) = [b for b in load_bets(led.conn) if b.ticker.endswith("-KC")]
    assert kc.pnl == lost == -kc.cost


def test_open_bets_show_cost_payout_profit_and_totals(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "paper.sqlite", Decimal("1000"))
    _fill(led, "KXEPLGAME-26NOV21ARSCHE-ARS", "0.55", "10", "0.10")
    _fill(led, "KXNFLGAME-26NOV20KCLV-LV", "0.20", "20", "0")
    page = _page(led, tmp_path)
    opened = _visible(_section(page, "frontopen"))
    for text in (
        "Arsenal to win",
        "10 at 55¢",
        "$5.60",
        "incl. $0.10 fee",
        "$10.00",
        "+$4.40",
        "Las Vegas Raiders to win",
        "20 at 20¢",
        "$4.00",
        "$20.00",
        "+$16.00",
        "Total, 2 open bets",
        "$9.60",
        "$30.00",
        "+$20.40",
        "Pays if it wins",
        "Profit if it wins",
        "Each contract pays $1 if its bet wins",
    ):
        assert text in opened, text
    assert "not every bet can win" not in opened
    # The big "Open bets" number and each trader card carry the same totals.
    top = _visible(_section(page, "front"))
    assert "$9.60 at stake, pays $30.00 if all win" in top
    traders = _visible(_section(page, "traders"))
    assert "Open now: 1 bet costing $4.00, paying $20.00 if all win ( +$16.00 )" in traders
    assert "Open now: 1 bet costing $5.60, paying $10.00 if all win ( +$4.40 )" in traders


def test_two_bets_on_one_game_are_flagged(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "paper.sqlite", Decimal("1000"))
    _fill(led, "KXEPLGAME-26NOV21ARSCHE-ARS", "0.55", "10", "0")
    _fill(led, "KXEPLGAME-26NOV21ARSCHE-ARS", "0.40", "10", "0", side="no")
    totals = open_totals(load_bets(led.conn))
    assert totals["shared_games"] == 1
    page = _page(led, tmp_path)
    assert "1 game has more than one bet" in _visible(_section(page, "frontopen"))


def test_results_show_paid_out_and_profit(tmp_path: Path) -> None:
    led = Ledger(tmp_path / "paper.sqlite", Decimal("1000"))
    _fill(led, "KXNFLGAME-26NOV20KCLV-LV", "0.30", "10", "0.10", result="yes")
    _fill(led, "KXEPLGAME-26NOV21ARSCHE-ARS", "0.40", "5", "0.05", result="no")
    page = _page(led, tmp_path)
    res = _visible(_section(page, "frontresults"))
    assert "Of these 2: 1 won, 1 lost, +$4.85 in total." in res
    assert "10 at 30¢" in res and "$3.10" in res and "$10.00" in res and "+$6.90" in res
    assert "5 at 40¢" in res and "$2.05" in res and "$0.00" in res and "-$2.05" in res
    assert "Paid out" in res
    assert "No open bets." in _visible(_section(page, "frontopen"))


def _bet(ticker: str, *, commence: datetime | None) -> Bet:
    return Bet(
        id=1,
        created_at=AFTER,
        strategy="sharp_lane",
        ticker=ticker,
        side="yes",
        price=Decimal("0.5"),
        count=Decimal("10"),
        fee=Decimal("0"),
        tags=(),
        commence=commence,
        clv_kalshi=None,
        result=None,
        settled_at=None,
        trader="edge",
        league="NFL",
        group="",
    )


def test_open_bets_carry_what_the_live_score_needs() -> None:
    kick = datetime(2026, 12, 13, 21, 5, tzinfo=timezone.utc)
    bet = _bet("KXNFLGAME-26DEC13LACLV-LAC", commence=kick)
    attrs = _score_attrs(bet, {}, {bet.event: "Los Angeles C vs Las Vegas"})
    info = json.loads(html.unescape(re.search(r'data-score="([^"]+)"', attrs).group(1)))  # type: ignore[union-attr]
    assert info["path"] == "football/nfl"
    assert info["sides"] == ["Los Angeles C", "Las Vegas"]
    assert "Los Angeles Chargers" in info["team"]
    # A draw names no team; the game title still finds the game.
    draw = _bet("KXEPLGAME-26DEC12LIVLEE-TIE", commence=kick)
    info = json.loads(
        html.unescape(
            re.search(  # type: ignore[union-attr]
                r'data-score="([^"]+)"', _score_attrs(draw, {}, {draw.event: "Liverpool vs Leeds"})
            ).group(1)
        )
    )
    assert info == {"path": "soccer/eng.1", "sides": ["Liverpool", "Leeds"], "team": []}
    # No kickoff time, or a league ESPN's scoreboard does not cover: no live score.
    assert _score_attrs(_bet("KXNFLGAME-26DEC13LACLV-LAC", commence=None), {}, {}) == ""
    assert _score_attrs(_bet("KXPGATOUR-26DEC13-SCH", commence=kick), {}, {}) == ""
