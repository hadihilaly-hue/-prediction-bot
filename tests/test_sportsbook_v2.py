from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from prediction_bot.config import Settings
from prediction_bot.engine import Engine
from prediction_bot.fees import FixedFee, fee_for_ticker
from prediction_bot.models import Block, Market, OutcomeSide, Signal
from prediction_bot.odds import OddsClient, consensus
from prediction_bot.paper.ledger import Ledger
from prediction_bot.series import SPORTSBOOK_SERIES
from prediction_bot.strategies import sportsbook_v2 as sportsbook_v2_module
from prediction_bot.strategies.sportsbook_v2 import (
    SportsbookV2Strategy,
    _parse_time,
    _ticker_date,
    _ticker_start_et,
)
from prediction_bot.strategies.sportsbook_v3 import SportsbookV3Strategy as _SportsbookV3Strategy
from prediction_bot.teams import team_for_code
from prediction_bot.venues.kalshi import parse_market
from tests.conftest import make_market as _make_market


def odds_event(
    event_id: str,
    home: str,
    away: str,
    commence: str,
    probabilities: dict[str, Decimal],
    *,
    updated: str | None = None,
) -> dict[str, object]:
    outcomes = [
        {"name": name, "price": str(Decimal(1) / probability)}
        for name, probability in probabilities.items()
    ]
    bookmakers: list[dict[str, object]] = [
        {
            "key": key,
            "markets": [{"key": "h2h", "outcomes": [dict(outcome) for outcome in outcomes]}],
        }
        for key in ("pinnacle", "circa", "betonlineag", "draftkings", "fanduel")
    ]
    if updated is not None:
        bookmakers[0]["last_update"] = updated
    return {
        "id": event_id,
        "home_team": home,
        "away_team": away,
        "commence_time": commence,
        "bookmakers": bookmakers,
    }


class FakeOdds:
    def __init__(self, events: list[dict[str, object]]) -> None:
        self.events = events
        self.calls = 0
        self.bypass_calls = 0

    def h2h(self, sport, bookmakers=None, *, bypass_cache=False):  # type: ignore[no-untyped-def]
        self.calls += 1
        self.bypass_calls += int(bypass_cache)
        return self.events


class FakeKalshi:
    def __init__(self, markets: dict[str, Market] | None = None) -> None:
        self.markets = markets or {}
        self.calls: list[str] = []

    def get_market(self, ticker: str) -> Market:
        self.calls.append(ticker)
        return self.markets[ticker]


class FakeFeeCache:
    def get(self, series: str) -> tuple[str, Decimal]:
        return "quadratic_with_maker_fees", Decimal(1)


_SportsbookV2Strategy = SportsbookV2Strategy


class SportsbookV2Strategy(_SportsbookV2Strategy):
    def __init__(self, settings, odds, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        if len(args) < 1:
            kwargs.setdefault("kalshi_client", FakeKalshi())
        if len(args) < 2:
            kwargs.setdefault("ledger", Ledger(":memory:", Decimal("1000")))
        super().__init__(settings, odds, *args, **kwargs)
        self.fee_cache = FakeFeeCache()


def make_market(*args, **kwargs):  # type: ignore[no-untyped-def]
    kwargs.setdefault("yes_bid_size", Decimal("100"))
    kwargs.setdefault("yes_ask_size", Decimal("100"))
    kwargs.setdefault("raw", {"rules_primary": "If the team wins the game."})
    return _make_market(*args, **kwargs)


def fixed_clock(value: str):
    return lambda: datetime.fromisoformat(value.replace("Z", "+00:00"))


class FakeV3Kalshi(FakeKalshi):
    def __init__(self, quote=None) -> None:  # type: ignore[no-untyped-def]
        super().__init__()
        self.quote = quote
        self.orderbook_calls: list[str] = []

    def get_orderbook(self, ticker: str, depth: int = 10):  # type: ignore[no-untyped-def]
        self.orderbook_calls.append(ticker)
        if self.quote is None:
            raise RuntimeError("no orderbook")
        return self.quote


class SportsbookV3Strategy(_SportsbookV3Strategy):
    def __init__(self, settings, odds, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        if len(args) < 1:
            kwargs.setdefault("kalshi_client", FakeV3Kalshi())
        if len(args) < 2:
            kwargs.setdefault("ledger", Ledger(":memory:", Decimal("1000")))
        super().__init__(settings, odds, *args, **kwargs)
        self.fee_cache = FakeFeeCache()


def v3_odds_event(
    *,
    updated: str = "2026-10-22T09:00:00Z",
    soft_only: bool = False,
    dk_outlier: bool = False,
    sharp_spread: bool = False,
    single_sharp: bool = False,
    miami_probability: Decimal = Decimal("0.65"),
) -> dict[str, object]:
    event = odds_event(
        "event-v3",
        "Miami Dolphins",
        "Minnesota Vikings",
        "2026-10-25T20:25:00Z",
        {
            "Miami Dolphins": miami_probability,
            "Minnesota Vikings": Decimal(1) - miami_probability,
        },
    )
    books = event["bookmakers"]
    assert isinstance(books, list)
    filtered = []
    for book in books:
        assert isinstance(book, dict)
        key = str(book["key"])
        if soft_only and key not in {"draftkings", "fanduel"}:
            continue
        if single_sharp and key not in {"pinnacle", "draftkings", "fanduel"}:
            continue
        book["last_update"] = updated
        outcomes = book["markets"][0]["outcomes"]
        for outcome in outcomes:
            probability = (
                miami_probability
                if outcome["name"] == "Miami Dolphins"
                else Decimal(1) - miami_probability
            )
            if dk_outlier and key == "draftkings":
                probability = (
                    Decimal("0.92") if outcome["name"] == "Miami Dolphins" else Decimal("0.08")
                )
            if sharp_spread and key == "circa":
                probability = (
                    Decimal("0.625") if outcome["name"] == "Miami Dolphins" else Decimal("0.375")
                )
            outcome["price"] = str(Decimal(1) / (probability * Decimal("1.05")))
        filtered.append(book)
    event["bookmakers"] = filtered
    return event


def v3_markets(
    open_interest: str = "200",
    yes_price: str = "0.56",
    yes_ask_size: str = "50",
) -> list[Market]:
    return [
        make_market(
            "KXNFLGAME-26OCT25MIAMIN-MIA",
            str(Decimal(yes_price) - Decimal("0.02")),
            yes_price,
            subtitle="Miami",
            raw={"rules_primary": "If Miami wins the game, then the market resolves to Yes."},
            open_interest=Decimal(open_interest),
            yes_ask_size=Decimal(yes_ask_size),
        ),
        make_market(
            "KXNFLGAME-26OCT25MIAMIN-MIN",
            "0.34",
            "0.36",
            subtitle="Minnesota",
            raw={"rules_primary": "If Minnesota wins the game, then the market resolves to Yes."},
            open_interest=Decimal(open_interest),
            yes_ask_size=Decimal(yes_ask_size),
        ),
    ]


def _run_single_sharp_scenario(
    settings,
    monkeypatch,
    *,
    series: str = "KXNCAAFGAME",
    bookmakers: tuple[str, ...] = ("pinnacle",),
    home_fair: str = "0.5525",
    home_ask: str = "0.50",
    spread: str = "0.02",
    depth: str = "60",
    cohort: str = "shadow",
    away_no_ask: str | None = None,
    reverse_legs: bool = False,
):  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.min_books = 2
    settings.min_books_by_sport = {}
    settings.v3_single_sharp_cohort = cohort
    code_to_id = {"HOME": "home-id", "AWAY": "away-id"}
    name_to_id = {"Synthetic Home": "home-id", "Synthetic Away": "away-id"}
    monkeypatch.setattr(
        sportsbook_v2_module,
        "team_for_code",
        lambda current_series, code, name=None: code_to_id.get(code),
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "team_for_odds_name",
        lambda sport, name: name_to_id.get(name),
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "kalshi_name_ok",
        lambda current_series, team_id, title: (
            title == ("Synthetic Home" if team_id == "home-id" else "Synthetic Away")
        ),
    )
    is_soccer = series in {"KXEPLGAME", "KXUELGAME", "KXUECLGAME"}
    home_probability = Decimal(home_fair)
    probabilities = (
        {
            "Synthetic Home": home_probability,
            "Synthetic Away": Decimal("0.20"),
            "Draw": Decimal(1) - home_probability - Decimal("0.20"),
        }
        if is_soccer
        else {
            "Synthetic Home": home_probability,
            "Synthetic Away": Decimal(1) - home_probability,
        }
    )
    odds = odds_event(
        f"single-sharp-{series}",
        "Synthetic Home",
        "Synthetic Away",
        "2026-10-27T20:00:00Z",
        probabilities,
    )
    event_books = odds["bookmakers"]
    assert isinstance(event_books, list)
    odds["bookmakers"] = [
        {**book, "last_update": "2026-10-23T00:00:00Z"}
        for book in event_books
        if book["key"] in bookmakers
    ]
    event_ticker = f"{series}-26OCT27HOMEB"
    rules_primary = SOCCER_RULES_PRIMARY if is_soccer else "If the team wins the game."
    home_price = Decimal(home_ask)
    quote_spread = Decimal(spread)
    home_bid = home_price - quote_spread
    away_bid = Decimal(1) - (home_price if away_no_ask is None else Decimal(away_no_ask))
    away_ask = away_bid + quote_spread
    markets = [
        make_market(
            f"{event_ticker}-HOME",
            str(home_bid),
            str(home_price),
            subtitle="Synthetic Home",
            raw={"rules_primary": rules_primary},
            yes_bid_size=Decimal(depth),
            yes_ask_size=Decimal(depth),
        ),
        make_market(
            f"{event_ticker}-AWAY",
            str(away_bid),
            str(away_ask),
            subtitle="Synthetic Away",
            raw={"rules_primary": rules_primary},
            yes_bid_size=Decimal(depth),
            yes_ask_size=Decimal(depth),
        ),
    ]
    if is_soccer:
        markets.append(
            make_market(
                f"{event_ticker}-TIE",
                "0.14",
                "0.16",
                subtitle="Tie",
                raw={"rules_primary": rules_primary},
                yes_bid_size=Decimal(depth),
                yes_ask_size=Decimal(depth),
            )
        )
    if reverse_legs:
        markets.reverse()
    ledger = Ledger(":memory:", Decimal("1000"))
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([odds]),
        kalshi_client=FakeV3Kalshi(),
        ledger=ledger,
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )
    result = Engine(settings, object(), [strategy], ledger).run_cycle(markets)  # type: ignore[arg-type]
    return ledger, strategy, result


SOCCER_RULES_PRIMARY = (
    "After 90 minutes plus stoppage time (does not include extra time or penalties)."
)


def test_v3_pinnacle_single_sharp_is_persisted_as_shadow_only(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    assert Settings(_env_file=None).v3_single_sharp_cohort == "shadow"
    ledger, strategy, result = _run_single_sharp_scenario(settings, monkeypatch, away_no_ask="0.52")

    row = ledger.conn.execute(
        "SELECT rules_version,reason,would_trade,fair,price,side,net_edge,tags,commence_time "
        "FROM shadow_decisions"
    ).fetchone()
    assert result.signals == []
    assert result.acted == []
    assert row is not None
    assert row[:3] == ("v3", "single_sharp", 1)
    assert abs(Decimal(row[3]) - Decimal("0.5525")) < Decimal("0.0001")
    assert row[4] == "0.50"
    assert row[5] == "yes"
    assert abs(Decimal(row[6]) - Decimal("0.035")) < Decimal("0.0001")
    assert row[7] == "single_sharp"
    assert row[8] == "2026-10-27T20:00:00+00:00"
    assert (
        ledger.conn.execute("SELECT COUNT(*) FROM blocks WHERE reason='few_books'").fetchone()[0]
        == 1
    )
    assert ledger.conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
    assert ledger.conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0] == 0
    ledger.record_shadow_decision(strategy.seen_single_sharp_decisions()[0], "v3", "single_sharp")
    assert ledger.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 1


def test_v3_circa_only_single_sharp_qualifies(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ledger, _strategy, _result = _run_single_sharp_scenario(
        settings, monkeypatch, bookmakers=("circa",)
    )

    assert ledger.conn.execute(
        "SELECT reason,COUNT(*) FROM shadow_decisions GROUP BY reason"
    ).fetchall() == [("single_sharp", 1)]


def test_v3_single_sharp_worst_case_uses_pessimistic_fair_for_no(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    settings.v3_devig_method = "worst_case"

    def differing_methods(_odds):  # type: ignore[no-untyped-def]
        return {
            "multiplicative": {
                "Synthetic Home": Decimal("0.60"),
                "Synthetic Away": Decimal("0.40"),
            },
            "power": {
                "Synthetic Home": Decimal("0.70"),
                "Synthetic Away": Decimal("0.30"),
            },
        }

    monkeypatch.setattr(sportsbook_v2_module, "devig_all", differing_methods)
    ledger, _strategy, _result = _run_single_sharp_scenario(
        settings,
        monkeypatch,
        home_ask="0.72",
        spread="0.03",
    )

    assert ledger.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 0


def test_v3_single_sharp_keeps_highest_edge_equivalent_side_independent_of_leg_order(
    settings, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    persisted = []
    for reverse_legs in (False, True):
        ledger, _strategy, result = _run_single_sharp_scenario(
            settings,
            monkeypatch,
            away_no_ask="0.45",
            reverse_legs=reverse_legs,
        )
        assert result.signals == []
        rows = ledger.conn.execute(
            "SELECT ticker,side,net_edge FROM shadow_decisions WHERE reason='single_sharp'"
        ).fetchall()
        assert len(rows) == 1
        persisted.append(rows[0])

    assert persisted[0] == persisted[1]
    assert persisted[0][0].endswith("-AWAY")
    assert persisted[0][1] == "no"
    assert Decimal(persisted[0][2]) > Decimal("0.06")


def test_v3_soccer_single_sharp_qualifies(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ledger, _strategy, _result = _run_single_sharp_scenario(
        settings,
        monkeypatch,
        series="KXUELGAME",
        home_fair="0.65",
    )

    assert (
        ledger.conn.execute(
            "SELECT COUNT(*) FROM shadow_decisions WHERE reason='single_sharp'"
        ).fetchone()[0]
        >= 1
    )


def test_v3_draftkings_only_remains_few_books(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ledger, _strategy, _result = _run_single_sharp_scenario(
        settings, monkeypatch, bookmakers=("draftkings",)
    )

    assert ledger.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 0
    assert (
        ledger.conn.execute("SELECT COUNT(*) FROM blocks WHERE reason='few_books'").fetchone()[0]
        == 1
    )


@pytest.mark.parametrize(
    "scenario",
    [
        {"spread": "0.04"},
        {"depth": "40"},
        {"home_fair": "0.5425"},
    ],
    ids=["wide-spread", "thin-ask", "net-edge-below-three-cents"],
)
def test_v3_single_sharp_requires_spread_depth_and_fee_plus_three_cents(
    settings, monkeypatch, scenario: dict[str, str]
) -> None:  # type: ignore[no-untyped-def]
    ledger, _strategy, _result = _run_single_sharp_scenario(settings, monkeypatch, **scenario)

    assert ledger.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 0


def test_v3_single_sharp_never_qualifies_nhl_or_when_disabled(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    nhl_ledger, _strategy, _result = _run_single_sharp_scenario(
        settings, monkeypatch, series="KXNHLGAME"
    )
    assert nhl_ledger.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 0

    disabled_ledger, _strategy, _result = _run_single_sharp_scenario(
        settings, monkeypatch, cohort="off"
    )
    assert disabled_ledger.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 0


def _settlement_test_markets(
    series: str, rules_primary: str, *, include_tie: bool = True
) -> list[Market]:
    event_ticker = f"{series}-26OCT25HOMAWAY"
    markets = [
        make_market(
            f"{event_ticker}-HOME",
            "0.37",
            "0.39",
            subtitle="Synthetic Home",
            raw={"rules_primary": rules_primary},
        ),
        make_market(
            f"{event_ticker}-AWAY",
            "0.28",
            "0.30",
            subtitle="Synthetic Away",
            raw={"rules_primary": rules_primary},
        ),
    ]
    if include_tie:
        markets.append(
            make_market(
                f"{event_ticker}-TIE",
                "0.18",
                "0.20",
                subtitle="Tie",
                raw={"rules_primary": rules_primary},
            )
        )
    return markets


def _fresh_settlement_odds_event(
    probabilities: dict[str, Decimal],
) -> dict[str, object]:
    event = odds_event(
        "settlement-test",
        "Synthetic Home",
        "Synthetic Away",
        "2026-10-25T20:00:00Z",
        probabilities,
    )
    bookmakers = event["bookmakers"]
    assert isinstance(bookmakers, list)
    for bookmaker in bookmakers:
        assert isinstance(bookmaker, dict)
        bookmaker["last_update"] = "2026-10-23T00:00:00Z"
    return event


def test_v3_uses_power_fair_and_defaults_to_no_longshot_haircut(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    settings.v3_devig_method = "power"
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    signal = next(
        signal for signal in strategy.evaluate(v3_markets()) if signal.side.value == "yes"
    )
    assert signal.rules_version == "v3"
    assert signal.fair_prob == signal.fair_pre_haircut
    assert signal.fair_prob == Decimal(json.loads(signal.devig_json)["power"])
    assert Settings(_env_file=None).v3_longshot_haircut == "off"


@pytest.mark.parametrize(
    ("series", "code", "swapped_title"),
    [
        ("KXNCAAFGAME", "USC", "South Carolina"),
        ("KXNCAAMBGAME", "ND", "Villanova"),
        ("KXUELGAME", "ACM", "Celtic"),
        ("KXUECLGAME", "AGF", "Braga"),
    ],
)
def test_v3_college_swapped_aliases_block_on_title_mismatch(
    settings, monkeypatch, series: str, code: str, swapped_title: str
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        sportsbook_v2_module, "team_for_code", lambda current_series, value, name=None: "team-id"
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "kalshi_name_ok",
        lambda current_series, team_id, title: title == "Expected team",
    )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    event_ticker = f"{series}-26OCT25TEST"
    rules_primary = (
        "After 90 minutes plus stoppage time (does not include extra time or penalties)."
        if series in {"KXUELGAME", "KXUECLGAME"}
        else "If the team wins the game."
    )
    markets = [
        make_market(
            f"{event_ticker}-{code}",
            "0.40",
            "0.41",
            subtitle=swapped_title,
            raw={"rules_primary": rules_primary},
        )
    ]
    if series in {"KXUELGAME", "KXUECLGAME"}:
        markets.append(
            make_market(
                f"{event_ticker}-TIE",
                "0.30",
                "0.31",
                subtitle="Tie",
                raw={"rules_primary": rules_primary},
            )
        )
    signals = strategy.evaluate(markets)

    assert signals == []
    assert any(
        block.reason == "title_mismatch" and block.ticker.endswith(f"-{code}")
        for block in strategy.seen_blocks()
    )


@pytest.mark.parametrize(
    "series",
    ["KXNCAAFGAME", "KXNCAAMBGAME", "KXUELGAME", "KXUECLGAME"],
)
def test_v3_college_mapping_sum_gate_runs_for_each_sport(
    settings, monkeypatch, series: str
) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    team_by_code = {"HOME": "home-id", "AWAY": "away-id", "DUP": "home-id"}
    team_by_name = {"Synthetic Home": "home-id", "Synthetic Away": "away-id"}
    monkeypatch.setattr(
        sportsbook_v2_module,
        "team_for_code",
        lambda current_series, code, name=None: team_by_code.get(code),
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "team_for_odds_name",
        lambda sport, name: team_by_name.get(name),
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "kalshi_name_ok",
        lambda current_series, team_id, title: (
            title == ("Synthetic Home" if team_id == "home-id" else "Synthetic Away")
        ),
    )
    is_soccer = series in {"KXUELGAME", "KXUECLGAME"}
    rules_primary = (
        "After 90 minutes plus stoppage time (does not include extra time or penalties)."
        if is_soccer
        else "If the team wins the game."
    )
    game = odds_event(
        "mapping-sum",
        "Synthetic Home",
        "Synthetic Away",
        "2026-10-25T20:00:00Z",
        (
            {
                "Synthetic Home": Decimal("0.40"),
                "Synthetic Away": Decimal("0.40"),
                "Draw": Decimal("0.20"),
            }
            if is_soccer
            else {"Synthetic Home": Decimal("0.60"), "Synthetic Away": Decimal("0.40")}
        ),
    )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([game]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )
    event_ticker = f"{series}-26OCT25HOMEB"

    markets = [
        make_market(
            f"{event_ticker}-HOME",
            "0.40",
            "0.41",
            subtitle="Synthetic Home",
            raw={"rules_primary": rules_primary},
        ),
        make_market(
            f"{event_ticker}-AWAY",
            "0.40",
            "0.41",
            subtitle="Synthetic Away",
            raw={"rules_primary": rules_primary},
        ),
        make_market(
            f"{event_ticker}-DUP",
            "0.40",
            "0.41",
            subtitle="Synthetic Home",
            raw={"rules_primary": rules_primary},
        ),
    ]
    if is_soccer:
        markets.append(
            make_market(
                f"{event_ticker}-TIE",
                "0.30",
                "0.31",
                subtitle="Tie",
                raw={"rules_primary": rules_primary},
            )
        )
    strategy.evaluate(markets)

    assert any(
        block.reason == "mapping_sum" and block.event_ticker == event_ticker
        for block in strategy.seen_blocks()
    )


def _patch_synthetic_team_mappings(monkeypatch: pytest.MonkeyPatch) -> None:
    team_by_code = {"HOME": "home-id", "AWAY": "away-id"}
    team_by_name = {"Synthetic Home": "home-id", "Synthetic Away": "away-id"}
    monkeypatch.setattr(
        sportsbook_v2_module,
        "team_for_code",
        lambda current_series, code, name=None: team_by_code.get(code),
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "team_for_odds_name",
        lambda sport, name: team_by_name.get(name),
    )
    monkeypatch.setattr(
        sportsbook_v2_module,
        "kalshi_name_ok",
        lambda current_series, team_id, title: (
            title == ("Synthetic Home" if team_id == "home-id" else "Synthetic Away")
        ),
    )


def test_v3_soccer_regulation_rules_with_draw_pass(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.max_gross_edge = Decimal("0.20")
    _patch_synthetic_team_mappings(monkeypatch)
    game = _fresh_settlement_odds_event(
        {
            "Synthetic Home": Decimal("0.45"),
            "Synthetic Away": Decimal("0.35"),
            "Draw": Decimal("0.20"),
        }
    )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([game]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    signals = strategy.evaluate(_settlement_test_markets("KXEPLGAME", SOCCER_RULES_PRIMARY))

    assert signals
    assert not any(block.reason == "settlement_rule_mismatch" for block in strategy.seen_blocks())


def test_v3_soccer_including_extra_time_rules_mismatch(settings) -> None:  # type: ignore[no-untyped-def]
    rules = "After 90 minutes plus stoppage time, including extra time and penalties."
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    strategy.evaluate(_settlement_test_markets("KXEPLGAME", rules))

    mismatch = next(
        block for block in strategy.seen_blocks() if block.reason == "settlement_rule_mismatch"
    )
    assert "rules_primary=" in mismatch.detail
    assert "including extra time" in mismatch.detail


def test_v3_soccer_without_kalshi_tie_leg_mismatches(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _patch_synthetic_team_mappings(monkeypatch)
    game = _fresh_settlement_odds_event(
        {
            "Synthetic Home": Decimal("0.45"),
            "Synthetic Away": Decimal("0.35"),
            "Draw": Decimal("0.20"),
        }
    )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([game]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    strategy.evaluate(
        _settlement_test_markets("KXEPLGAME", SOCCER_RULES_PRIMARY, include_tie=False)
    )

    assert any(
        block.reason == "settlement_rule_mismatch" and "missing a TIE leg" in block.detail
        for block in strategy.seen_blocks()
    )


def test_v3_soccer_consensus_without_draw_mismatches(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _patch_synthetic_team_mappings(monkeypatch)
    game = _fresh_settlement_odds_event(
        {"Synthetic Home": Decimal("0.60"), "Synthetic Away": Decimal("0.40")}
    )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([game]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    strategy.evaluate(_settlement_test_markets("KXEPLGAME", SOCCER_RULES_PRIMARY))

    assert any(
        block.reason == "settlement_rule_mismatch" and "missing a Draw probability" in block.detail
        for block in strategy.seen_blocks()
    )


def test_v3_nhl_wins_phrase_passes_settlement_gate(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.max_gross_edge = Decimal("0.20")
    _patch_synthetic_team_mappings(monkeypatch)
    game = _fresh_settlement_odds_event(
        {"Synthetic Home": Decimal("0.55"), "Synthetic Away": Decimal("0.45")}
    )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([game]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    signals = strategy.evaluate(
        _settlement_test_markets(
            "KXNHLGAME",
            "If Synthetic Home wins the game, then the market resolves to Yes.",
            include_tie=False,
        )
    )

    assert signals
    assert not any(block.reason == "settlement_rule_mismatch" for block in strategy.seen_blocks())


def test_v3_unknown_series_blocks_settlement_rule(settings) -> None:  # type: ignore[no-untyped-def]
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    strategy.evaluate(
        [make_market("KXUNKNOWN-26OCT25TEST-HOME", "0.40", "0.41", subtitle="Synthetic Home")]
    )

    assert any(block.reason == "settlement_rule_unknown" for block in strategy.seen_blocks())


def test_v2_ignores_settlement_rule_mismatch(settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.max_gross_edge = Decimal("0.20")
    _patch_synthetic_team_mappings(monkeypatch)
    game = _fresh_settlement_odds_event(
        {"Synthetic Home": Decimal("0.55"), "Synthetic Away": Decimal("0.45")}
    )
    strategy = SportsbookV2Strategy(
        settings,
        FakeOdds([game]),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    signals = strategy.evaluate(
        _settlement_test_markets(
            "KXNFLGAME", "Rules text that does not contain the winner phrase.", include_tie=False
        )
    )

    assert signals
    assert not any(block.reason.startswith("settlement_rule_") for block in strategy.seen_blocks())


def test_v3_dq_stop_counts_settlement_rule_mismatches(settings) -> None:  # type: ignore[no-untyped-def]
    now = datetime.fromisoformat("2026-10-23T00:00:00+00:00")
    markets = [
        make_market(
            f"KXNFLGAME-26OCT25TEST{index}-HOME",
            "0.40",
            "0.41",
            subtitle="Synthetic Home",
            raw={"rules_primary": "Rules with no required settlement phrase."},
        )
        for index in range(10)
    ]
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([]),
        clock=lambda: now,
    )

    assert strategy.evaluate(markets) == []
    assert sum(block.reason == "settlement_rule_mismatch" for block in strategy.seen_blocks()) == 10
    assert any(block.reason == "dq_stop" for block in strategy.seen_blocks())


def test_settlement_rules_cover_every_sportsbook_series() -> None:
    path = Path(__file__).parents[1] / "src/prediction_bot/data/settlement_rules.json"
    rules = json.loads(path.read_text())
    assert set(rules) == set(SPORTSBOOK_SERIES)
    for entry in rules.values():
        assert set(entry) == {
            "sport_key",
            "outcome_type",
            "required_phrases",
            "odds_market",
            "needs_draw",
        }
        assert entry["required_phrases"]


def test_v3_maker_first_prices_from_bid_fair_fee_and_edge(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    settings.v3_execution = "maker_first"
    markets = v3_markets()
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    signal = next(
        signal
        for signal in strategy.evaluate(markets)
        if signal.ticker.endswith("-MIA") and signal.side.value == "yes"
    )
    market = next(market for market in markets if market.ticker == signal.ticker)
    assert signal.maker_price is not None
    per_contract_fee = fee_for_ticker(
        signal.ticker,
        signal.maker_price,
        Decimal(1),
        "maker",
        schedule=FixedFee(signal.fee_type or "", signal.fee_multiplier or Decimal(0)),
        rounding=settings.fee_rounding,
    )
    assert signal.maker_price == min(
        market.quote.bid_for(signal.side) + Decimal("0.01"),  # type: ignore[operator]
        signal.fair_prob - per_contract_fee - settings.v2_min_net_edge,
    )
    assert signal.maker_price < signal.limit_price


def test_v3_large_gap_uses_haircut_fair_for_the_threshold(settings) -> None:  # type: ignore[no-untyped-def]
    # Pre-v5 floor and threshold: this test is about another gate.
    settings.v2_price_floor = Decimal("0.10")
    settings.v3_low_price_threshold_multiplier = Decimal("1")
    settings.max_gross_edge = Decimal("0.07")
    settings.v3_longshot_haircut = "slope"
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(miami_probability=Decimal("0.25"))]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    signals = strategy.evaluate(v3_markets(yes_price="0.17"))
    miami_yes = next(
        signal
        for signal in signals
        if signal.ticker.endswith("-MIA") and signal.side.value == "yes"
    )
    assert "large_gap" not in miami_yes.tags
    assert not any(
        block.reason == "big_edge" and block.ticker.endswith("-MIA")
        for block in strategy.seen_blocks()
    )


def test_v3_draftkings_outlier_does_not_trigger_sharp_dispersion(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(dk_outlier=True)]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    signals = strategy.evaluate(v3_markets())
    assert signals
    assert not any(block.reason == "dispersion" for block in strategy.seen_blocks())


def test_v3_soft_reference_uses_all_book_spread_gate(settings) -> None:  # type: ignore[no-untyped-def]
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(soft_only=True, dk_outlier=True)]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    assert strategy.evaluate(v3_markets()) == []
    assert any(block.reason == "dispersion" for block in strategy.seen_blocks())


def test_v3_one_sharp_book_does_not_apply_dispersion_gate(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(single_sharp=True, dk_outlier=True)]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    strategy.evaluate(v3_markets())
    assert not any(block.reason == "dispersion" for block in strategy.seen_blocks())


def test_v3_soft_reference_is_tagged(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(soft_only=True)]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    signals = strategy.evaluate(v3_markets())
    assert signals
    assert all(signal.reference_source == "soft_reference" for signal in signals)
    assert all("soft_reference" in signal.tags for signal in signals)


def test_v3_discards_stale_books_and_blocks_when_too_few_remain(settings) -> None:  # type: ignore[no-untyped-def]
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(updated="2026-10-22T05:00:00Z")]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    assert strategy.evaluate(v3_markets()) == []
    assert any(block.reason == "stale_books" for block in strategy.seen_blocks())


def test_v3_deep_book_with_zero_open_interest_passes(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    assert strategy.evaluate(v3_markets(open_interest="0"))
    assert not any(block.reason == "thin_market" for block in strategy.seen_blocks())


def test_v3_blocks_a_15_contract_ask_depth(settings) -> None:  # type: ignore[no-untyped-def]
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    assert strategy.evaluate(v3_markets(yes_ask_size="15")) == []
    assert any(
        block.reason == "thin_market" and "ask_depth=15" in block.detail
        for block in strategy.seen_blocks()
    )


def v3_position_key() -> str:
    event_ticker = "KXNFLGAME-26OCT25MIAMIN"
    return f"{event_ticker}:{team_for_code('KXNFLGAME', 'MIA')}"


def seed_large_gap_record(ledger: Ledger, now: datetime) -> None:
    ledger.record_blocks(
        [
            Block(
                reason="big_edge",
                strategy="sportsbook_v2",
                ticker="KXNFLGAME-26OCT25MIAMIN-MIA",
                event_ticker="KXNFLGAME-26OCT25MIAMIN",
                created_at=now - timedelta(hours=3),
                position_key=v3_position_key(),
            )
        ]
    )


def test_v3_large_gap_requires_persistence_refetch_and_tight_sharp_books(
    settings,
) -> None:  # type: ignore[no-untyped-def]
    now = datetime.fromisoformat("2026-10-22T10:00:00+00:00")
    ledger = Ledger(":memory:", Decimal("1000"))
    seed_large_gap_record(ledger, now)
    kalshi = FakeV3Kalshi(v3_markets()[0].quote)
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=kalshi,
        ledger=ledger,
        clock=lambda: now,
    )
    signal = next(
        signal
        for signal in strategy.evaluate(v3_markets())
        if signal.ticker.endswith("-MIA") and signal.side.value == "yes"
    )
    normal_settings = settings.model_copy(update={"max_gross_edge": Decimal("0.20")})
    normal_strategy = SportsbookV3Strategy(
        normal_settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=lambda: now,
    )
    normal = next(
        signal
        for signal in normal_strategy.evaluate(v3_markets())
        if signal.ticker.endswith("-MIA") and signal.side.value == "yes"
    )
    assert "large_gap" in signal.tags
    assert signal.size == normal.size // 2
    assert kalshi.orderbook_calls


@pytest.mark.parametrize(
    ("failure", "expected_detail"),
    [
        ("no_persistence", "no same-position"),
        ("refreshed_price", "refreshed gross edge"),
        ("wide_sharp", "sharp-book dispersion"),
        ("few_sharp", "fewer than two sharp books"),
        ("mode_block", "v3_large_gap_mode=block"),
        ("over_limit", "exceeds v3_large_gap_max"),
    ],
)
def test_v3_large_gap_failure_conditions_block(
    settings, failure: str, expected_detail: str
) -> None:  # type: ignore[no-untyped-def]
    now = datetime.fromisoformat("2026-10-22T10:00:00+00:00")
    ledger = Ledger(":memory:", Decimal("1000"))
    if failure != "no_persistence":
        seed_large_gap_record(ledger, now)
    refreshed_price = "0.60" if failure == "refreshed_price" else "0.56"
    refreshed = v3_markets(yes_price=refreshed_price)[0].quote
    settings.v3_large_gap_mode = "block" if failure == "mode_block" else "reverify"
    market_price = "0.50" if failure == "over_limit" else "0.56"
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds(
            [
                v3_odds_event(
                    sharp_spread=failure == "wide_sharp",
                    soft_only=failure == "few_sharp",
                )
            ]
        ),
        kalshi_client=FakeV3Kalshi(refreshed),
        ledger=ledger,
        clock=lambda: now,
    )
    assert strategy.evaluate(v3_markets(yes_price=market_price)) == []
    blocks = [block for block in strategy.seen_blocks() if block.reason == "big_edge"]
    assert blocks
    assert expected_detail in blocks[0].detail


def test_v3_data_quality_stop_suppresses_entries_when_mapping_failures_dominate(
    settings,
) -> None:  # type: ignore[no-untyped-def]
    now = datetime.fromisoformat("2026-10-22T10:00:00+00:00")
    markets = []
    for index in range(10):
        event_ticker = f"KXNFLGAME-26OCT25MIAMIN{index}"
        markets.append(
            make_market(
                f"{event_ticker}-MIA",
                "0.54",
                "0.56",
                subtitle="Not Miami",
                open_interest=Decimal("200"),
                raw={"rules_primary": "If Miami wins the game."},
            )
        )
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=lambda: now,
    )
    assert strategy.evaluate(markets) == []
    assert any(block.reason == "title_mismatch" for block in strategy.seen_blocks())
    assert any(block.reason == "dq_stop" for block in strategy.seen_blocks())


def test_v3_blocks_an_open_position_key_from_reentry(settings) -> None:  # type: ignore[no-untyped-def]
    now = datetime.fromisoformat("2026-10-22T10:00:00+00:00")
    settings.max_gross_edge = Decimal("0.20")
    ledger = Ledger(":memory:", Decimal("1000"))
    first = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(updated="2026-10-22T14:00:00Z")]),
        kalshi_client=FakeV3Kalshi(),
        ledger=ledger,
        clock=lambda: now,
    )
    signal = next(
        signal
        for signal in first.evaluate(v3_markets())
        if signal.ticker.endswith("-MIA") and signal.side.value == "yes"
    )
    ledger.record_fill(
        "sportsbook_v3",
        signal.ticker,
        signal.side,
        signal.limit_price,
        Decimal(1),
        Decimal(0),
        signal.fair_prob,
        now,
        rules_version="v3",
        position_key=signal.position_key,
        event_ticker=signal.event_ticker,
    )
    second = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(updated="2026-10-22T14:00:00Z")]),
        kalshi_client=FakeV3Kalshi(),
        ledger=ledger,
        clock=lambda: now,
    )
    assert second.evaluate(v3_markets()) == []
    assert any(block.reason == "already_held" for block in second.seen_blocks())


def test_v3_blocks_reentry_after_same_et_day_settlement(settings) -> None:  # type: ignore[no-untyped-def]
    now = datetime.fromisoformat("2026-10-22T10:00:00+00:00")
    settings.max_gross_edge = Decimal("0.20")
    ledger = Ledger(":memory:", Decimal("1000"))
    first = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=ledger,
        clock=lambda: now,
    )
    signal = next(
        signal
        for signal in first.evaluate(v3_markets())
        if signal.ticker.endswith("-MIA") and signal.side.value == "yes"
    )
    ledger.record_fill(
        "sportsbook_v3",
        signal.ticker,
        signal.side,
        signal.limit_price,
        Decimal(1),
        Decimal(0),
        signal.fair_prob,
        now,
        rules_version="v3",
        position_key=signal.position_key,
        event_ticker=signal.event_ticker,
    )
    ledger.settle(signal.ticker, signal.side, at=now + timedelta(hours=4))

    second = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event(updated="2026-10-22T14:00:00Z")]),
        kalshi_client=FakeV3Kalshi(),
        ledger=ledger,
        clock=lambda: now + timedelta(hours=5),
    )
    assert second.evaluate(v3_markets()) == []
    assert any(block.reason == "already_held" for block in second.seen_blocks())


def test_time_parsers_handle_utc_and_market_ticker_time() -> None:
    assert _parse_time("2026-10-25T20:25:00Z") == datetime(
        2026, 10, 25, 20, 25, tzinfo=timezone.utc
    )
    assert _parse_time("2026-10-25T20:25:00") == datetime(2026, 10, 25, 20, 25, tzinfo=timezone.utc)
    assert _parse_time("not-a-time") is None
    assert _ticker_date("KXMLBGAME-26OCT041600SDMIL") is not None
    assert _ticker_date("KXMLBGAME-invalid") is None
    encoded = _ticker_start_et("KXMLBGAME-26OCT041600SDMIL")
    assert encoded is not None
    assert encoded.astimezone(timezone.utc) == datetime(2026, 10, 4, 20, tzinfo=timezone.utc)
    assert _ticker_start_et("KXNFLGAME-26OCT04KCLV") is None


def test_settings_and_provider_parsers_preserve_v2_fields() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        shadow_strategies="sportsbook_arb, underdog_value",
    )
    assert settings.rules_version == "v1"
    assert settings.shadow_strategies == ["sportsbook_arb", "underdog_value"]
    assert settings.max_gross_edge == Decimal("0.07")
    assert settings.big_edge_whitelist == []
    assert settings.v2_disabled_sports == ["basketball_nba"]
    assert settings.exp_road_dog_enabled is True
    assert settings.exp_line_move_points == Decimal("0.03")
    assert settings.kickoff_buffer_minutes["americanfootball_nfl"] == 30
    assert settings.kickoff_buffer_default_minutes == 15
    assert settings.v2_position_bankroll_fraction == Decimal("0.02")
    assert settings.v2_event_bankroll_fraction == Decimal("0.02")
    assert settings.min_books == 2
    assert settings.max_book_spread == Decimal("0.03")
    assert settings.v3_min_open_interest == Decimal("0")
    assert settings.v3_min_ask_depth == Decimal("50")
    assert settings.longshot_haircut == "slope"

    market = parse_market(
        {
            "ticker": "KXMLSGAME-26OCT25LAFCLAG-LAG",
            "event_ticker": "KXMLSGAME-26OCT25LAFCLAG",
            "yes_sub_title": "Los Angeles G",
            "last_price_dollars": "0.53",
        }
    )
    assert market.last_price == Decimal("0.53")
    assert market.event_ticker == "KXMLSGAME-26OCT25LAFCLAG"

    event = odds_event(
        "nfl",
        "Kansas City Chiefs",
        "Las Vegas Raiders",
        "2026-10-25T20:25:00Z",
        {"Kansas City Chiefs": Decimal("0.5"), "Las Vegas Raiders": Decimal("0.5")},
        updated="2026-10-23T06:55:00Z",
    )
    parsed = consensus(event, ["pinnacle"])
    assert parsed is not None
    assert parsed.book_updates == {"pinnacle": "2026-10-23T06:55:00Z"}


def test_odds_client_bypass_cache_for_approved_refetch() -> None:
    import httpx

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[], headers={"x-requests-last": "1"})

    client = OddsClient("test-key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    client.h2h("americanfootball_nfl", ["pinnacle"])
    client.h2h("americanfootball_nfl", ["pinnacle"])
    assert calls == 1
    client.h2h("americanfootball_nfl", ["pinnacle"], bypass_cache=True)
    assert calls == 2


def test_v2_deduplicates_two_way_no_and_yes_to_canonical_position(settings) -> None:  # type: ignore[no-untyped-def]
    commence = "2026-10-25T20:25:00Z"
    settings.min_lead_hours = 0
    game = odds_event(
        "kc-lv",
        "Kansas City Chiefs",
        "Las Vegas Raiders",
        commence,
        {
            "Kansas City Chiefs": Decimal("0.2"),
            "Las Vegas Raiders": Decimal("0.8"),
        },
    )
    strategy = SportsbookV2Strategy(
        settings, FakeOdds([game]), clock=fixed_clock("2026-10-23T00:00:00Z")
    )
    kc = make_market(
        "KXNFLGAME-26OCT25KCLV-KC",
        "0.18",
        "0.21",
        subtitle="Kansas City",
    )
    lv = make_market(
        "KXNFLGAME-26OCT25KCLV-LV",
        "0.74",
        "0.76",
        subtitle="Las Vegas",
    )
    signals = strategy.evaluate([kc, lv])
    assert len(signals) == 1
    assert signals[0].ticker == lv.ticker
    assert signals[0].position_key == "KXNFLGAME-26OCT25KCLV:las-vegas-raiders"
    assert signals[0].rules_version == "v2"
    assert signals[0].event_ticker == "KXNFLGAME-26OCT25KCLV"
    assert signals[0].tags == ("value",)
    assert signals[0].commence_time == datetime(2026, 10, 25, 20, 25, tzinfo=timezone.utc)


def test_entry_window_candidate_is_shadowed_but_not_traded(settings, tmp_path) -> None:  # type: ignore[no-untyped-def]
    # Pre-v5 floor and threshold: this test is about another gate.
    settings.v2_price_floor = Decimal("0.10")
    settings.v3_low_price_threshold_multiplier = Decimal("1")
    from prediction_bot.engine import Engine

    settings.min_lead_hours = 72
    commence = "2026-10-25T20:25:00Z"
    game = odds_event(
        "kc-lv",
        "Kansas City Chiefs",
        "Las Vegas Raiders",
        commence,
        {
            "Kansas City Chiefs": Decimal("0.2"),
            "Las Vegas Raiders": Decimal("0.8"),
        },
    )
    ledger = Ledger(tmp_path / "entry-window.sqlite", Decimal("1000"))
    strategy = SportsbookV2Strategy(
        settings,
        FakeOdds([game]),
        ledger=ledger,
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )
    markets = [
        make_market(
            "KXNFLGAME-26OCT25KCLV-KC",
            "0.20",
            "0.22",
            subtitle="Kansas City",
        ),
        make_market(
            "KXNFLGAME-26OCT25KCLV-LV",
            "0.74",
            "0.76",
            subtitle="Las Vegas",
        ),
    ]
    engine = Engine(settings, object(), [strategy], ledger)  # type: ignore[arg-type]
    assert engine.run_cycle(markets).acted == []
    assert any(
        block.reason == "net_edge" and block.event_ticker == "KXNFLGAME-26OCT25KCLV"
        for block in strategy.seen_blocks()
    )
    assert strategy.seen_feed_pulls() == {"americanfootball_nfl": 0}
    near_misses = strategy.seen_near_miss_decisions()
    assert near_misses
    near_miss, reason = near_misses[0]
    assert reason == "entry_window"
    assert near_miss.strategy == "sportsbook_v2"
    assert near_miss.size == 0
    assert near_miss.limit_price == Decimal("0.22")
    assert near_miss.fair_prob is not None
    assert near_miss.edge is not None
    assert near_miss.commence_time == datetime(2026, 10, 25, 20, 25, tzinfo=timezone.utc)
    assert ledger.conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
    decision = ledger.conn.execute(
        "SELECT rules_version,window,would_trade,reason FROM shadow_decisions"
    ).fetchone()
    assert decision == ("v2", "24-72h", 1, "entry_window")


def test_near_miss_ledger_dedupes_by_day_and_caps_each_run(tmp_path: Path) -> None:
    created = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)
    commence = created + timedelta(hours=100)
    ledger = Ledger(tmp_path / "near-miss-ledger.sqlite", Decimal("1000"))
    candidates = [
        (
            Signal(
                strategy="sportsbook_v2",
                ticker=f"KXNCAAFGAME-26OCT27G{index}-H",
                side=OutcomeSide.yes,
                fair_prob=Decimal("0.70"),
                limit_price=Decimal("0.60"),
                edge=Decimal("-0.01"),
                size=Decimal(0),
                created_at=created,
                rules_version="v2",
                position_key=f"KXNCAAFGAME-26OCT27G{index}:home",
                event_ticker=f"KXNCAAFGAME-26OCT27G{index}",
                commence_time=commence,
            ),
            "net_edge" if index < 12 else "entry_window" if index < 17 else None,
        )
        for index in range(20)
    ]
    decisions = [(signal, reason) for signal, reason in candidates if reason is not None]

    assert len(candidates) == 20
    assert ledger.record_near_miss_decisions(decisions) == 17
    assert ledger.record_near_miss_decisions(decisions) == 0
    rows = ledger.conn.execute(
        "SELECT would_trade,reason,price,fair,net_edge FROM shadow_decisions ORDER BY id"
    ).fetchall()
    assert len(rows) == 17
    assert rows[0] == (0, "net_edge", "0.60", "0.70", "-0.01")
    assert rows[-1][1] == "entry_window"

    capped = Ledger(tmp_path / "near-miss-cap.sqlite", Decimal("1000"))
    capped_decisions = [
        (
            Signal(
                strategy="sportsbook_v2",
                ticker=f"KXNCAAFGAME-26OCT27C{index}-H",
                side=OutcomeSide.no,
                fair_prob=Decimal("0.60"),
                limit_price=Decimal("0.50"),
                edge=Decimal("-0.02"),
                size=Decimal(0),
                created_at=created,
                rules_version="v2",
                position_key=f"KXNCAAFGAME-26OCT27C{index}:away",
                event_ticker=f"KXNCAAFGAME-26OCT27C{index}",
                commence_time=commence,
            ),
            "net_edge",
        )
        for index in range(450)
    ]
    assert capped.record_near_miss_decisions(capped_decisions) == 400
    assert capped.conn.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0] == 400


def test_near_miss_cap_round_robins_strategies(tmp_path: Path) -> None:
    created = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)
    items: list[tuple[Signal, str]] = []
    for strategy, rules_version, count in (
        ("sportsbook_v2", "v2", 450),
        ("sportsbook_v3", "v3", 50),
    ):
        for index in range(count):
            event_ticker = f"KXNCAAFGAME-26OCT27{strategy}{index}"
            items.append(
                (
                    Signal(
                        strategy=strategy,
                        ticker=f"{event_ticker}-HOME",
                        side=OutcomeSide.yes,
                        fair_prob=Decimal("0.70"),
                        limit_price=Decimal("0.60"),
                        edge=Decimal("-0.01"),
                        size=Decimal(0),
                        created_at=created,
                        rules_version=rules_version,
                        position_key=f"{event_ticker}:home",
                        event_ticker=event_ticker,
                        commence_time=created + timedelta(hours=100),
                    ),
                    "net_edge",
                )
            )
    ledger = Ledger(tmp_path / "near-miss-round-robin.sqlite", Decimal("1000"))

    assert ledger.record_near_miss_decisions(items, cap=400) == 400
    counts = ledger.conn.execute(
        "SELECT strategy,COUNT(*) FROM shadow_decisions GROUP BY strategy ORDER BY strategy"
    ).fetchall()
    assert counts == [("sportsbook_v2", 350), ("sportsbook_v3", 50)]


def test_near_miss_batch_keeps_highest_edge_for_duplicate_key(tmp_path: Path) -> None:
    from dataclasses import replace

    created = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)
    yes_signal = Signal(
        strategy="sportsbook_v2",
        ticker="KXNFLGAME-26OCT25KCLV-LV",
        side=OutcomeSide.yes,
        fair_prob=Decimal("0.60"),
        limit_price=Decimal("0.50"),
        edge=Decimal("0.005"),
        size=Decimal(0),
        created_at=created,
        rules_version="v2",
        position_key="KXNFLGAME-26OCT25KCLV:team",
        event_ticker="KXNFLGAME-26OCT25KCLV",
        commence_time=created + timedelta(hours=30),
    )
    no_signal = replace(
        yes_signal,
        ticker="KXNFLGAME-26OCT25KCLV-NO",
        side=OutcomeSide.no,
        edge=Decimal("0.015"),
    )
    ledger = Ledger(tmp_path / "near-miss-best-edge.sqlite", Decimal("1000"))

    assert (
        ledger.record_near_miss_decisions(
            [(yes_signal, "entry_window"), (no_signal, "entry_window")]
        )
        == 1
    )
    row = ledger.conn.execute("SELECT side,net_edge FROM shadow_decisions").fetchone()
    assert row == ("no", "0.015")


def test_entry_window_would_trade_shadow_is_deduped_per_utc_day(tmp_path: Path) -> None:
    from dataclasses import replace

    created = datetime(2026, 10, 23, 23, 30, tzinfo=timezone.utc)
    signal = Signal(
        strategy="sportsbook_v2",
        ticker="KXNFLGAME-26OCT25KCLV-LV",
        side=OutcomeSide.yes,
        fair_prob=Decimal("0.70"),
        limit_price=Decimal("0.60"),
        edge=Decimal("0.10"),
        size=Decimal(1),
        created_at=created,
        rules_version="v2",
        position_key="KXNFLGAME-26OCT25KCLV:las-vegas-raiders",
        event_ticker="KXNFLGAME-26OCT25KCLV",
        commence_time=created + timedelta(hours=30),
    )
    ledger = Ledger(tmp_path / "entry-window-dedupe.sqlite", Decimal("1000"))

    ledger.record_shadow_decision(signal, "v2", reason="entry_window")
    ledger.record_shadow_decision(
        replace(signal, created_at=created + timedelta(minutes=30)),
        "v2",
        reason="entry_window",
    )
    ledger.record_shadow_decision(
        replace(signal, created_at=created + timedelta(days=1)),
        "v2",
        reason="entry_window",
    )

    assert (
        ledger.conn.execute(
            "SELECT COUNT(*) FROM shadow_decisions WHERE reason='entry_window'"
        ).fetchone()[0]
        == 2
    )


def test_entry_window_dedupe_separates_would_trade_and_near_miss(tmp_path: Path) -> None:
    from dataclasses import replace

    created = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)
    signal = Signal(
        strategy="sportsbook_v2",
        ticker="KXNFLGAME-26OCT25KCLV-LV",
        side=OutcomeSide.yes,
        fair_prob=Decimal("0.70"),
        limit_price=Decimal("0.60"),
        edge=Decimal("0.10"),
        size=Decimal(1),
        created_at=created,
        rules_version="v2",
        position_key="KXNFLGAME-26OCT25KCLV:las-vegas-raiders",
        event_ticker="KXNFLGAME-26OCT25KCLV",
        commence_time=created + timedelta(hours=30),
    )
    near_miss = replace(signal, edge=Decimal("-0.01"), size=Decimal(0))

    near_miss_first = Ledger(tmp_path / "near-miss-first.sqlite", Decimal("1000"))
    assert near_miss_first.record_near_miss_decisions([(near_miss, "entry_window")]) == 1
    near_miss_first.record_shadow_decision(signal, "v2", reason="entry_window")
    near_miss_first.record_shadow_decision(
        replace(signal, created_at=created + timedelta(minutes=30)),
        "v2",
        reason="entry_window",
    )
    assert near_miss_first.conn.execute(
        "SELECT would_trade,reason FROM shadow_decisions ORDER BY id"
    ).fetchall() == [(0, "entry_window"), (1, "entry_window")]

    would_trade_first = Ledger(tmp_path / "would-trade-first.sqlite", Decimal("1000"))
    would_trade_first.record_shadow_decision(signal, "v2", reason="entry_window")
    assert would_trade_first.record_near_miss_decisions([(near_miss, "entry_window")]) == 1
    assert would_trade_first.record_near_miss_decisions([(near_miss, "entry_window")]) == 0
    assert would_trade_first.conn.execute(
        "SELECT would_trade,reason FROM shadow_decisions ORDER BY id"
    ).fetchall() == [(1, "entry_window"), (0, "entry_window")]


def test_kickoff_guard_uses_sport_buffer(settings) -> None:  # type: ignore[no-untyped-def]
    cases = [
        (
            "KXNFLGAME-26OCT04KCLV",
            "Kansas City Chiefs",
            "Las Vegas Raiders",
            "KC",
            "LV",
            "Kansas City",
            "Las Vegas",
            "2026-10-04T20:25:00Z",
        ),
        (
            "KXNFLGAME-26OCT04DENSF",
            "Denver Broncos",
            "San Francisco 49ers",
            "DEN",
            "SF",
            "Denver",
            "San Francisco",
            "2026-10-04T20:25:00Z",
        ),
        (
            "KXNFLGAME-26OCT04MIAMIN",
            "Miami Dolphins",
            "Minnesota Vikings",
            "MIA",
            "MIN",
            "Miami",
            "Minnesota",
            "2026-10-04T20:05:00Z",
        ),
    ]
    for event_ticker, home, away, home_code, away_code, home_title, away_title, commence in cases:
        game = odds_event(
            event_ticker,
            home,
            away,
            commence,
            {home: Decimal("0.5"), away: Decimal("0.5")},
        )
        strategy = SportsbookV2Strategy(
            settings, FakeOdds([game]), clock=fixed_clock("2026-10-04T22:21:00Z")
        )
        markets = [
            make_market(
                f"{event_ticker}-{home_code}",
                "0.49",
                "0.5",
                subtitle=home_title,
            ),
            make_market(
                f"{event_ticker}-{away_code}",
                "0.49",
                "0.5",
                subtitle=away_title,
            ),
        ]
        assert strategy.evaluate(markets) == []
        assert any(block.reason == "kickoff_guard" for block in strategy.seen_blocks())


def test_big_edge_requires_whitelist_and_both_fresh_quotes(settings, tmp_path) -> None:  # type: ignore[no-untyped-def]
    event_ticker = "KXNFLGAME-26OCT25MIAMIN"
    settings.min_lead_hours = 0
    mia = make_market(f"{event_ticker}-MIA", "0.77", "0.78", subtitle="Miami")
    minnesota = make_market(f"{event_ticker}-MIN", "0.21", "0.22", subtitle="Minnesota")
    game = odds_event(
        "mia-min",
        "Miami Dolphins",
        "Minnesota Vikings",
        "2026-10-25T20:05:00Z",
        {
            "Miami Dolphins": Decimal("0.88"),
            "Minnesota Vikings": Decimal("0.12"),
        },
    )
    settings.min_edge = Decimal("0.02")
    odds = FakeOdds([game])
    kalshi = FakeKalshi({mia.ticker: mia, minnesota.ticker: minnesota})
    ledger = Ledger(tmp_path / "big-edge.sqlite", Decimal("100"))
    strategy = SportsbookV2Strategy(
        settings,
        odds,
        kalshi,
        ledger,
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )
    from prediction_bot.engine import Engine

    result = Engine(settings, object(), [strategy], ledger).run_cycle([mia, minnesota])  # type: ignore[arg-type]
    assert result.signals == []
    assert len(kalshi.calls) >= 1
    assert odds.bypass_calls == 0
    assert ledger.conn.execute("SELECT COUNT(*) FROM edge_reviews").fetchone()[0] >= 1
    assert (
        ledger.conn.execute("SELECT COUNT(*) FROM blocks WHERE reason='big_edge'").fetchone()[0]
        >= 1
    )
    assert ledger.conn.execute("SELECT COUNT(*) FROM quote_snapshots").fetchone()[0] == 2

    settings.big_edge_whitelist = [mia.ticker]
    whitelisted_odds = FakeOdds([game])
    fresh_kalshi = FakeKalshi({mia.ticker: mia, minnesota.ticker: minnesota})
    whitelisted_ledger = Ledger(tmp_path / "whitelist.sqlite", Decimal("100"))
    whitelisted = SportsbookV2Strategy(
        settings,
        whitelisted_odds,
        fresh_kalshi,
        whitelisted_ledger,
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )
    result = Engine(settings, object(), [whitelisted], whitelisted_ledger).run_cycle(
        [mia, minnesota]
    )  # type: ignore[arg-type]
    assert result.acted
    assert whitelisted_odds.bypass_calls == 1
    reviews = whitelisted_ledger.conn.execute(
        "SELECT ticker, confirmed, whitelisted FROM edge_reviews"
    ).fetchall()
    assert any(row == (mia.ticker, 1, 1) for row in reviews)


def test_confirmed_big_edge_refetch_cannot_raise_the_fair(settings, tmp_path) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.longshot_haircut = "none"
    event_ticker = "KXNFLGAME-26OCT25MIAMIN"
    mia = make_market(f"{event_ticker}-MIA", "0.64", "0.65", subtitle="Miami")
    minnesota = make_market(f"{event_ticker}-MIN", "0.20", "0.22", subtitle="Minnesota")
    old_game = odds_event(
        "mia-min",
        "Miami Dolphins",
        "Minnesota Vikings",
        "2026-10-25T20:05:00Z",
        {"Miami Dolphins": Decimal("0.78"), "Minnesota Vikings": Decimal("0.22")},
    )
    fresh_game = odds_event(
        "mia-min",
        "Miami Dolphins",
        "Minnesota Vikings",
        "2026-10-25T20:05:00Z",
        {"Miami Dolphins": Decimal("0.90"), "Minnesota Vikings": Decimal("0.10")},
    )

    class RefetchOdds(FakeOdds):
        def h2h(self, sport, bookmakers=None, *, bypass_cache=False):  # type: ignore[no-untyped-def]
            self.bypass_calls += int(bypass_cache)
            return [fresh_game] if bypass_cache else [old_game]

    settings.big_edge_whitelist = [mia.ticker]
    strategy = SportsbookV2Strategy(
        settings,
        RefetchOdds([old_game]),
        FakeKalshi({mia.ticker: mia}),
        Ledger(tmp_path / "big-edge-clamp.sqlite", Decimal("1000")),
        clock=fixed_clock("2026-10-23T00:00:00Z"),
    )

    signals = strategy.evaluate([mia, minnesota])
    signal = next(item for item in signals if item.ticker == mia.ticker)
    review = next(item for item in strategy.seen_edge_reviews() if item.ticker == mia.ticker)

    assert review.confirmed
    assert review.refetched_fair == Decimal("0.9")
    assert signal.fair_pre_haircut <= Decimal("0.78")
    assert Decimal("0.78") - signal.fair_pre_haircut < Decimal("1e-20")


def test_equivalent_leg_sizing_tries_the_next_candidate_with_depth(settings) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.longshot_haircut = "none"
    settings.max_gross_edge = Decimal("0.40")
    game = odds_event(
        "mia-min",
        "Miami Dolphins",
        "Minnesota Vikings",
        "2026-10-25T20:05:00Z",
        {"Miami Dolphins": Decimal("0.70"), "Minnesota Vikings": Decimal("0.30")},
    )
    strategy = SportsbookV2Strategy(
        settings, FakeOdds([game]), clock=fixed_clock("2026-10-23T00:00:00Z")
    )
    mia = make_market(
        "KXNFLGAME-26OCT25MIAMIN-MIA",
        "0.54",
        "0.55",
        subtitle="Miami",
        yes_ask_size=100,
    )
    minnesota = make_market(
        "KXNFLGAME-26OCT25MIAMIN-MIN",
        "0.58",
        "0.62",
        subtitle="Minnesota",
        yes_bid_size=0,
    )

    signals = strategy.evaluate([mia, minnesota])

    assert len(signals) == 1
    assert signals[0].ticker == mia.ticker


def test_mlb_doubleheader_tickers_select_their_encoded_games(settings) -> None:  # type: ignore[no-untyped-def]
    settings.min_lead_hours = 0
    settings.longshot_haircut = "none"
    settings.max_gross_edge = Decimal("0.20")
    settings.v2_min_net_edge = Decimal("0.01")
    games = [
        odds_event(
            "sd-mil-1",
            "San Diego Padres",
            "Milwaukee Brewers",
            "2026-10-04T20:00:00Z",
            {"San Diego Padres": Decimal("0.60"), "Milwaukee Brewers": Decimal("0.40")},
        ),
        odds_event(
            "sd-mil-2",
            "San Diego Padres",
            "Milwaukee Brewers",
            "2026-10-04T23:00:00Z",
            {"San Diego Padres": Decimal("0.70"), "Milwaukee Brewers": Decimal("0.30")},
        ),
    ]
    strategy = SportsbookV2Strategy(
        settings, FakeOdds(games), clock=fixed_clock("2026-10-03T12:00:00Z")
    )
    markets = [
        make_market(
            f"KXMLBGAME-26OCT041600SDMIL-{code}",
            "0.49",
            "0.50",
            subtitle=title,
        )
        for code, title in (("SD", "San Diego"), ("MIL", "Milwaukee"))
    ] + [
        make_market(
            f"KXMLBGAME-26OCT041900SDMIL-{code}",
            "0.49",
            "0.50",
            subtitle=title,
        )
        for code, title in (("SD", "San Diego"), ("MIL", "Milwaukee"))
    ]

    signals = strategy.evaluate(markets)
    by_event = {signal.event_ticker: signal.fair_pre_haircut for signal in signals}

    assert Decimal("0.6") - by_event["KXMLBGAME-26OCT041600SDMIL"] < Decimal("1e-20")
    assert Decimal("0.7") - by_event["KXMLBGAME-26OCT041900SDMIL"] < Decimal("1e-20")


def test_mls_mapping_uses_galaxy_fair_not_lafc_fair(settings) -> None:  # type: ignore[no-untyped-def]
    # Pre-v5 floor and threshold: this test is about another gate.
    settings.v2_price_floor = Decimal("0.10")
    settings.v3_low_price_threshold_multiplier = Decimal("1")
    event_ticker = "KXMLSGAME-26OCT25LAFCLAG"
    settings.min_lead_hours = 0
    settings.longshot_haircut = "none"
    game = odds_event(
        "lafc-lag",
        "Los Angeles FC",
        "LA Galaxy",
        "2026-10-25T20:00:00Z",
        {
            "Los Angeles FC": Decimal("0.614"),
            "LA Galaxy": Decimal("0.186"),
            "Draw": Decimal("0.2"),
        },
    )
    strategy = SportsbookV2Strategy(
        settings, FakeOdds([game]), clock=fixed_clock("2026-10-23T00:00:00Z")
    )
    lafc = make_market(f"{event_ticker}-LAFC", "0.59", "0.60", subtitle="Los Angeles F")
    lag = make_market(f"{event_ticker}-LAG", "0.13", "0.14", subtitle="Los Angeles G")
    tie = make_market(f"{event_ticker}-TIE", "0.19", "0.20", subtitle="Tie")
    signals = strategy.evaluate([lafc, lag, tie])
    galaxy = next(signal for signal in signals if signal.ticker == lag.ticker)
    assert galaxy.fair_prob < Decimal("0.2")
    assert galaxy.fair_pre_haircut is not None
    assert abs(galaxy.fair_pre_haircut - Decimal("0.186")) < Decimal("0.001")
    assert galaxy.position_key == f"{event_ticker}:la-galaxy"
    assert not any(
        block.reason in {"mapping_failed", "mapping_sum"} for block in strategy.seen_blocks()
    )


def test_missing_alias_fails_closed_and_ticker_start_mismatch(settings) -> None:  # type: ignore[no-untyped-def]
    game = odds_event(
        "sd-mil",
        "San Diego Padres",
        "Milwaukee Brewers",
        "2026-10-04T20:00:00Z",
        {
            "San Diego Padres": Decimal("0.5"),
            "Milwaukee Brewers": Decimal("0.5"),
        },
    )
    strategy = SportsbookV2Strategy(
        settings, FakeOdds([game]), clock=fixed_clock("2026-10-04T22:21:00Z")
    )
    sd = make_market(
        "KXMLBGAME-26OCT041600SDMIL-UNMAPPED",
        "0.49",
        "0.5",
        subtitle="San Diego",
    )
    mil = make_market(
        "KXMLBGAME-26OCT041600SDMIL-MIL",
        "0.49",
        "0.5",
        subtitle="Milwaukee",
    )
    assert strategy.evaluate([sd, mil]) == []
    assert any(block.reason == "mapping_failed" for block in strategy.seen_blocks())
    assert (
        strategy._start_mismatch(
            sd.event_ticker,
            [sd, mil],
            datetime(2026, 10, 4, 22, tzinfo=timezone.utc),
        )
        == "MLB ticker start differs from commence by more than 60 minutes"
    )
    assert (
        strategy._start_mismatch(
            "KXNFLGAME-26OCT25KCLV",
            [
                make_market(
                    "KXNFLGAME-26OCT25KCLV-KC",
                    "0.49",
                    "0.5",
                    subtitle="Kansas City",
                    expected_expiration=datetime(2026, 10, 26, 2, tzinfo=timezone.utc),
                )
            ],
            datetime(2026, 10, 25, 20, tzinfo=timezone.utc),
        )
        is None
    )
    bad_expiry = make_market(
        "KXNFLGAME-26OCT25KCLV-KC",
        "0.49",
        "0.5",
        subtitle="Kansas City",
        expected_expiration=datetime(2026, 10, 26, 3, tzinfo=timezone.utc),
    )
    assert (
        strategy._start_mismatch(
            "KXNFLGAME-26OCT25KCLV",
            [bad_expiry],
            datetime(2026, 10, 25, 20, tzinfo=timezone.utc),
        )
        == "Kalshi expected expiration is outside the allowed game-end window"
    )
    lad_atl = odds_event(
        "lad-atl",
        "Los Angeles Dodgers",
        "Atlanta Braves",
        "2026-10-06T19:00:00Z",
        {
            "Los Angeles Dodgers": Decimal("0.5"),
            "Atlanta Braves": Decimal("0.5"),
        },
    )
    baseball = SportsbookV2Strategy(
        settings,
        FakeOdds([lad_atl]),
        clock=fixed_clock("2026-10-06T10:00:00Z"),
    )
    assert (
        baseball.evaluate(
            [
                make_market(
                    "KXMLBGAME-26OCT061800LADATL-UNMAPPED",
                    "0.49",
                    "0.5",
                    subtitle="Los Angeles",
                ),
                make_market(
                    "KXMLBGAME-26OCT061800LADATL-ATL",
                    "0.49",
                    "0.5",
                    subtitle="Atlanta",
                ),
            ]
        )
        == []
    )
    assert any(block.reason == "mapping_failed" for block in baseball.seen_blocks())


def test_in_play_rules_use_first_quote_and_consensus_snapshots(settings, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from prediction_bot.models import QuoteSnapshot

    ledger = Ledger(tmp_path / "in-play.sqlite", Decimal("100"))
    before = datetime(2026, 10, 1, tzinfo=timezone.utc)
    prior = odds_event(
        "edm-sj",
        "Edmonton Oilers",
        "San Jose Sharks",
        "2026-10-30T03:00:00Z",
        {
            "Edmonton Oilers": Decimal("0.5"),
            "San Jose Sharks": Decimal("0.5"),
        },
    )
    from prediction_bot.odds import consensus

    prior_consensus = consensus(prior, ["pinnacle"])
    assert prior_consensus is not None
    ledger.record_consensus({"icehockey_nhl": {"edm-sj": prior_consensus}}, at=before)
    ticker = "KXNHLGAME-26OCT10EDMSJ-EDM"
    ledger.record_quote_snapshots(
        [
            QuoteSnapshot(
                ticker=ticker,
                event_ticker=ticker.rsplit("-", 1)[0],
                yes_bid=Decimal("0.49"),
                yes_ask=Decimal("0.5"),
                last_price=Decimal("0.5"),
                volume=Decimal(1),
                open_interest=Decimal(1),
                created_at=before,
            )
        ]
    )
    current = odds_event(
        "edm-sj",
        "Edmonton Oilers",
        "San Jose Sharks",
        "2026-10-30T03:00:00Z",
        {
            "Edmonton Oilers": Decimal("0.956"),
            "San Jose Sharks": Decimal("0.044"),
        },
    )
    current_consensus = consensus(current, ["pinnacle"])
    assert current_consensus is not None
    market = make_market(ticker, "0.01", "0.02", subtitle="Edmonton")
    strategy = SportsbookV2Strategy(
        settings,
        FakeOdds([current]),
        ledger=ledger,
        clock=fixed_clock("2026-10-24T00:00:00Z"),
    )
    reasons = {
        reason
        for reason, _ in strategy._in_play_reasons(
            ticker.rsplit("-", 1)[0],
            current_consensus,
            datetime(2026, 10, 30, 3, tzinfo=timezone.utc),
            [market],
            datetime(2026, 10, 24, tzinfo=timezone.utc),
        )
    }
    assert "in_play:consensus_extreme" in reasons
    assert "in_play:consensus_jump" in reasons
    assert "in_play:kalshi_extreme" in reasons


def test_v3_reports_matched_game_to_kalshi_event_links(settings) -> None:  # type: ignore[no-untyped-def]
    settings.max_gross_edge = Decimal("0.20")
    strategy = SportsbookV3Strategy(
        settings,
        FakeOdds([v3_odds_event()]),
        kalshi_client=FakeV3Kalshi(),
        ledger=Ledger(":memory:", Decimal("1000")),
        clock=fixed_clock("2026-10-22T10:00:00Z"),
    )
    markets = v3_markets()
    strategy.evaluate(markets)
    links = strategy.seen_event_links()
    assert set(links.values()) == {markets[0].event_ticker}
    assert set(links) <= {
        game.event_id for games in strategy.seen_consensus().values() for game in games.values()
    }
    strategy.evaluate([])
    assert strategy.seen_event_links() == {}


@pytest.mark.parametrize(
    ("code", "subtitle"),
    [("CEL", "NK Celje"), ("CEL", "Celtic"), ("LEV", "Leverkusen"), ("LEV", "Levski Sofia")],
)
def test_v3_shared_uel_codes_map_by_kalshi_name(settings, code: str, subtitle: str) -> None:  # type: ignore[no-untyped-def]
    """UEL reuses CEL and LEV for two clubs each; the market subtitle picks the club."""
    strategy = SportsbookV3Strategy(
        settings, FakeOdds([]), clock=fixed_clock("2026-12-02T00:00:00Z")
    )
    event_ticker = f"KXUELGAME-26DEC10{code}OLY"
    rules_primary = (
        "After 90 minutes plus stoppage time (does not include extra time or penalties)."
    )
    markets = [
        make_market(
            f"{event_ticker}-{code}",
            "0.40",
            "0.41",
            subtitle=subtitle,
            raw={"rules_primary": rules_primary},
        ),
        make_market(
            f"{event_ticker}-OLY",
            "0.30",
            "0.31",
            subtitle="Olympiacos",
            raw={"rules_primary": rules_primary},
        ),
        make_market(
            f"{event_ticker}-TIE",
            "0.30",
            "0.31",
            subtitle="Tie",
            raw={"rules_primary": rules_primary},
        ),
    ]
    strategy.evaluate(markets)

    reasons = {block.reason for block in strategy.seen_blocks()}
    assert "mapping_failed" not in reasons
    assert "title_mismatch" not in reasons
    assert "no_odds_match" in reasons
