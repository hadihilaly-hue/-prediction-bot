"""No-betting-change proof: run fixed betting inputs through the engine on a ledger and
dump the paper orders, fills and cash they produce, canonically.

Used by tests/test_betting_proof.py (against a golden file made with main's code) and
by hand on a copy of the real ledger, on two branches, to compare their output byte for
byte:

    python -m tests.betting_proof <ledger copy> <out.json>

Three cycles, each with the repo's default settings plus the switch that turns its path
on: strict v3 taker entries (SportsbookV3Strategy on fixture odds), the sharp lane (one
entry at the ask, one resting order) and the underdog lane (one resting order). Columns
the code fills from the wall clock rather than the engine's clock are replaced with
"<wall-clock>"; everything else is compared as stored.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from prediction_bot.config import Settings
from prediction_bot.engine import Engine
from prediction_bot.models import Market, OutcomeSide, SharpLaneCandidate
from prediction_bot.paper.ledger import Ledger
from prediction_bot.strategies.underdog_value import UnderdogValueStrategy
from tests.conftest import make_market
from tests.test_sportsbook_v2 import (
    FakeOdds,
    FakeV3Kalshi,
    SportsbookV3Strategy,
    fixed_clock,
    v3_markets,
    v3_odds_event,
)

V3_CLOCK = "2026-10-22T10:00:00Z"
SHARP_NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
SHARP_EVENTS = ("KXNFLGAME-26DEC01PRFAAA", "KXNFLGAME-26DEC02PRFBBB")
UD_EVENT = "KXNFLGAME-26DEC09PRFLVSF"
WALL_CLOCK = "<wall-clock>"
# Columns written from datetime.now() (not the engine clock): identical runs differ.
VOLATILE = {
    "fills": {"created_at"},
    "paper_orders": {"created_at", "status_at", "expires_at", "commence_time"},
}
TABLES = ("fills", "paper_orders")
# Columns added on purpose after main (phase 3 stamps each row with its settings version);
# left out so everything main stored is still compared byte for byte.
ADDED_COLUMNS = {"settings_version"}


def _settings(path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        paper_db_path=path, rules_version="v3", paper_starting_cash=Decimal("1000")
    )
    values.update(overrides)
    settings = Settings(_env_file=None, **values)  # type: ignore[call-arg]
    return settings


class _SharpFeed:
    name = "sportsbook_v3"
    rules_version = "v3"

    def __init__(self, candidates: list[SharpLaneCandidate]) -> None:
        self.candidates = candidates

    def evaluate(self, markets: list[Market]) -> list[Any]:
        return []

    def seen_sharp_lane_candidates(self) -> list[SharpLaneCandidate]:
        return self.candidates

    def seen_sharp_lane_events(self) -> set[str]:
        return {c.event_ticker for c in self.candidates}


def _candidate(event: str, fair: str, bid: str, ask: str) -> SharpLaneCandidate:
    ticker = f"{event}-AAA"
    return SharpLaneCandidate(
        created_at=SHARP_NOW,
        ticker=ticker,
        side=OutcomeSide.yes,
        event_ticker=event,
        position_key=f"{event}:aaa",
        sport="americanfootball_nfl",
        fair=Decimal(fair),
        mid=(Decimal(bid) + Decimal(ask)) / 2,
        bid=Decimal(bid),
        ask=Decimal(ask),
        commence_time=SHARP_NOW + timedelta(days=5),
        fee_type="quadratic_with_maker_fees",
        fee_multiplier=Decimal(1),
        gates=("blocked_net_edge",),
        near_miss_reason="net_edge",
        measure_only=False,
    )


class _NoCandles:
    def get_candlesticks(self, *_args: object, **_kwargs: object) -> list[dict[str, Any]]:
        return []

    def create_order(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("paper only")


def _ud_odds() -> dict[str, Any]:
    outcomes = [
        {"name": "San Francisco 49ers", "price": 1.30},
        {"name": "Las Vegas Raiders", "price": 4.0},
    ]
    return {
        "id": "proof-lvsf",
        "home_team": "San Francisco 49ers",
        "away_team": "Las Vegas Raiders",
        "commence_time": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
        "bookmakers": [
            {"key": book, "markets": [{"key": "h2h", "outcomes": outcomes}]}
            for book in ("pinnacle", "draftkings")
        ],
    }


class _UdOdds:
    def h2h(self, sport: str, bookmakers: list[str] | None = None) -> list[dict[str, Any]]:
        return [_ud_odds()] if sport == "americanfootball_nfl" else []


def _max_ids(ledger: Ledger) -> dict[str, int]:
    return {
        table: int(ledger.conn.execute(f"SELECT COALESCE(MAX(id),0) FROM {table}").fetchone()[0])
        for table in TABLES
    }


def run_scenario(path: Path) -> dict[str, Any]:
    """Run the three cycles on the ledger at `path` (modified in place: pass a copy)."""
    ledger = Ledger(path, Decimal("1000"))
    before = _max_ids(ledger)
    cash_before = str(ledger.cash)

    # 1. strict v3 taker entries
    v3 = _settings(path)
    v3.max_gross_edge = Decimal("0.20")
    strategy = SportsbookV3Strategy(
        v3,
        FakeOdds([v3_odds_event(miami_probability=Decimal("0.60"))]),
        kalshi_client=FakeV3Kalshi(),
        ledger=ledger,
        clock=fixed_clock(V3_CLOCK),
    )
    Engine(v3, FakeV3Kalshi(), [strategy], ledger, clock=fixed_clock(V3_CLOCK)).run_cycle(  # type: ignore[arg-type]
        v3_markets()
    )

    # 2. sharp lane: one entry at the ask, one resting order
    sharp = _settings(path, sharp_lane="paper")
    feed = _SharpFeed(
        [
            _candidate(SHARP_EVENTS[0], "0.56", "0.48", "0.52"),
            _candidate(SHARP_EVENTS[1], "0.53", "0.48", "0.52"),
        ]
    )
    Engine(sharp, _NoCandles(), [feed], ledger, clock=lambda: SHARP_NOW).run_cycle([])  # type: ignore[arg-type,list-item]

    # 3. underdog lane: a resting order inside a wide spread
    ud = _settings(
        path,
        underdog_lane="paper",
        min_edge=Decimal("0.01"),
        odds_bookmakers=["pinnacle", "draftkings"],
    )
    markets = [
        make_market(f"{UD_EVENT}-LV", "0.16", "0.19", subtitle="Las Vegas"),
        make_market(f"{UD_EVENT}-SF", "0.81", "0.84", subtitle="San Francisco"),
    ]
    Engine(
        ud,
        _NoCandles(),  # type: ignore[arg-type]
        [],
        ledger,
        shadow_strategies=[UnderdogValueStrategy(ud, odds_client=_UdOdds())],  # type: ignore[arg-type]
    ).run_cycle(markets)

    out: dict[str, Any] = {"cash_before": cash_before, "cash_after": str(ledger.cash)}
    for table in TABLES:
        cur = ledger.conn.execute(f"SELECT * FROM {table} WHERE id>? ORDER BY id", (before[table],))
        names = [d[0] for d in cur.description]
        out[table] = [
            {
                name: (WALL_CLOCK if name in VOLATILE[table] and value is not None else value)
                for name, value in zip(names, row, strict=True)
                if name not in ADDED_COLUMNS
            }
            for row in cur.fetchall()
        ]
    ledger.conn.close()
    return out


def dumps(result: dict[str, Any]) -> str:
    return json.dumps(result, indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(dumps(run_scenario(Path(sys.argv[1]))))
