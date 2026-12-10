from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from prediction_bot.fees import FEE_MODEL_VERSION
from prediction_bot.models import (
    Block,
    EdgeReview,
    MakerShadowCandidate,
    MakerShadowUpdate,
    Market,
    OutcomeSide,
    QuoteSnapshot,
    Signal,
)

if TYPE_CHECKING:
    from prediction_bot.feed_selection import FeedStat
    from prediction_bot.injuries import InjurySnapshotRow
    from prediction_bot.odds import ConsensusOdds

log = logging.getLogger(__name__)


# Underdog lane (`prediction_bot.underdog_lane`): `underdog_value` picks placed as real
# paper entries. Its fills and paper orders carry the tag; the instant-fill comparison
# book lives in `shadow_decisions` under the reason. Position keys are prefixed so the
# lane never shares a key with a v3 position.
UNDERDOG_LANE_STRATEGY = "underdog_value"
UNDERDOG_LANE_TAG = "underdog_lane"
UNDERDOG_LANE_REASON = "underdog_lane"
UNDERDOG_LANE_RULES = "v1"
UNDERDOG_LANE_KEY_PREFIX = "ud:"
# Underdog lane in shadow mode (`PBOT_UNDERDOG_LANE=shadow`): its resting orders carry
# NO_CASH_TAG, reserve no cash and, when the market trades through them, are booked in
# `shadow_decisions` under this reason instead of `fills`; picks at the ask go there too.
NO_CASH_TAG = "no_cash"
UNDERDOG_LANE_NOCASH_REASON = "underdog_lane_nocash"
# A switched-off cohort's entries (cohort_switch.py): booked without cash under this
# reason (sharp lane, strict v3) and tagged so in every case.
COHORT_NOCASH_REASON = "cohort_nocash"
COHORT_NOCASH_TAG = "cohort_nocash"

# Sharp lane (`prediction_bot.sharp_lane`): v3's sharp-backed sides as real paper entries.
# Its own strategy and rules version keep it out of every v3 cap, gate and cohort; the
# instant-fill twin lives in `shadow_decisions` under the reason.
SHARP_LANE_STRATEGY = "sharp_lane"
SHARP_LANE_TAG = "sharp_lane"
SHARP_LANE_REASON = "sharp_lane"
SHARP_LANE_RULES = "sharp_lane"
SHARP_LANE_KEY_PREFIX = "sl:"


def lane_fill_sql(alias: str = "") -> str:
    """SQL condition selecting the lane's rows of `fills` or `paper_orders`."""
    dot = f"{alias}." if alias else ""
    return (
        f"{dot}strategy='{UNDERDOG_LANE_STRATEGY}' AND "
        f"(',' || COALESCE({dot}tags,'') || ',') LIKE '%,{UNDERDOG_LANE_TAG},%'"
    )


def sharp_lane_sql(alias: str = "") -> str:
    """SQL condition selecting the sharp lane's rows of `fills` or `paper_orders`."""
    dot = f"{alias}." if alias else ""
    return (
        f"{dot}strategy='{SHARP_LANE_STRATEGY}' AND "
        f"(',' || COALESCE({dot}tags,'') || ',') LIKE '%,{SHARP_LANE_TAG},%'"
    )


def no_cash_sql(alias: str = "") -> str:
    """SQL condition selecting `paper_orders` that never touch cash."""
    dot = f"{alias}." if alias else ""
    return f"(',' || COALESCE({dot}tags,'') || ',') LIKE '%,{NO_CASH_TAG},%'"


def describe(
    title: str,
    ticker: str,
    strategy: str,
    side: OutcomeSide,
    price: Decimal,
    fair: Decimal,
    verb: str,
) -> str:
    """Plain English, e.g. 'Fresno St. wins — NO: Kalshi says 9%, we say 12%; bought at 9¢'.

    `book_scanner` legs are one half of a YES+NO pair whose `fair` is 1 - other leg's ask,
    not an outcome probability, so they are described as an arbitrage instead.
    """
    what = title.rstrip(".?") or ticker
    s, cents = side.value.upper(), f"{price * 100:.0f}¢"
    if strategy == "book_scanner":
        pair = (price + Decimal(1) - fair) * 100
        return (
            f"{what} — {s} leg of a YES+NO arbitrage: {verb} at {cents};"
            f" pair costs {pair:.0f}¢ for a $1 payout"
        )
    return (
        f"{what} — {s}: Kalshi says {price * 100:.0f}%, we say {fair * 100:.0f}%; {verb} at {cents}"
    )


def decision_window(created_at: datetime, commence_time: datetime | None) -> str:
    if commence_time is None:
        return "unknown"
    created_utc = (
        created_at.replace(tzinfo=timezone.utc)
        if created_at.tzinfo is None
        else created_at.astimezone(timezone.utc)
    )
    commence_utc = (
        commence_time.replace(tzinfo=timezone.utc)
        if commence_time.tzinfo is None
        else commence_time.astimezone(timezone.utc)
    )
    lead = commence_utc - created_utc
    return (
        "72h+"
        if lead >= timedelta(hours=72)
        else "24-72h"
        if lead >= timedelta(hours=24)
        else "2-24h"
        if lead >= timedelta(hours=2)
        else "<2h"
    )


SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    fair_prob TEXT NOT NULL,
    limit_price TEXT NOT NULL,
    edge TEXT NOT NULL,
    size TEXT NOT NULL,
    rationale TEXT NOT NULL,
    acted INTEGER NOT NULL DEFAULT 0,
    rules_version TEXT,
    position_key TEXT,
    event_ticker TEXT,
    tags TEXT,
    commence_time TEXT,
    devig_json TEXT,
    reference_source TEXT,
    book_count INTEGER,
    book_spread TEXT,
    book_probs_json TEXT,
    fair_pre_haircut TEXT,
    fee_type TEXT,
    fee_multiplier TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    price TEXT NOT NULL,
    count TEXT NOT NULL,
    fee TEXT NOT NULL,
    fair_prob TEXT NOT NULL,
    net_edge TEXT,
    rules_version TEXT,
    position_key TEXT,
    event_ticker TEXT,
    tags TEXT,
    commence_time TEXT,
    fee_model_version TEXT,
    fee_paid TEXT,
    clv_exit TEXT,
    clv_kalshi_bid TEXT,
    clv_status TEXT,
    commence_time_backfill TEXT,
    commence_source TEXT
);
CREATE TABLE IF NOT EXISTS series_fees (
    series_ticker TEXT PRIMARY KEY,
    fee_type TEXT NOT NULL,
    fee_multiplier TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS maker_shadow (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    position_key TEXT NOT NULL,
    price TEXT NOT NULL,
    size TEXT NOT NULL,
    fair TEXT NOT NULL,
    maker_fee TEXT NOT NULL,
    status TEXT NOT NULL,
    status_at TEXT NOT NULL,
    trade_through_at TEXT,
    event_ticker TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    commence_time TEXT,
    clv_kalshi TEXT,
    clv_gameday TEXT,
    rules_version TEXT,
    fill_trade_through_at TEXT,
    fill_optimistic_at TEXT,
    scored_at TEXT,
    score_attempts INTEGER NOT NULL DEFAULT 0,
    score_status TEXT NOT NULL DEFAULT 'pending',
    cancel_reason TEXT,
    clv_exit TEXT,
    clv_kalshi_bid TEXT
);
CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    strategy TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    position_key TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    price TEXT NOT NULL,
    size TEXT NOT NULL,
    fair TEXT NOT NULL,
    maker_fee TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    commence_time TEXT,
    status TEXT NOT NULL,
    status_at TEXT NOT NULL,
    filled_at TEXT,
    fill_rule TEXT,
    cancel_reason TEXT,
    tags TEXT
);
CREATE TABLE IF NOT EXISTS execution_mode_log (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    requested TEXT NOT NULL,
    resolved TEXT NOT NULL,
    reason TEXT NOT NULL,
    taker_n INTEGER NOT NULL,
    taker_mean TEXT,
    taker_ci_low TEXT,
    maker_scored INTEGER NOT NULL,
    maker_clv_n INTEGER NOT NULL,
    maker_mean TEXT
);
CREATE TABLE IF NOT EXISTS settlements (
    ticker TEXT PRIMARY KEY,
    settled_at TEXT NOT NULL,
    result TEXT NOT NULL,
    pnl TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS injury_snapshots (
    id INTEGER PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    sport TEXT NOT NULL,
    team_id TEXT NOT NULL,
    athlete TEXT NOT NULL,
    position TEXT,
    status TEXT,
    status_type TEXT,
    reported_at TEXT,
    detail TEXT,
    run_id INTEGER
);
CREATE INDEX IF NOT EXISTS injury_snapshots_team_reported
    ON injury_snapshots(team_id, reported_at);
CREATE INDEX IF NOT EXISTS injury_snapshots_athlete_time
    ON injury_snapshots(sport, team_id, athlete, fetched_at);
CREATE TABLE IF NOT EXISTS halts (
    day TEXT PRIMARY KEY,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cash (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    balance TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS event_titles (
    event_ticker TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    sub_title TEXT,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    ran_at TEXT NOT NULL,
    strategies TEXT NOT NULL,
    scanned INTEGER NOT NULL,
    signals INTEGER NOT NULL,
    filled INTEGER NOT NULL,
    settled INTEGER NOT NULL,
    cash TEXT NOT NULL,
    open_cost TEXT NOT NULL,
    odds_used INTEGER,
    odds_remaining INTEGER,
    trigger_reason TEXT
);
CREATE TABLE IF NOT EXISTS odds_snapshots (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    feed TEXT NOT NULL,
    event_id TEXT NOT NULL,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    commence_time TEXT NOT NULL,
    team TEXT NOT NULL,
    prob TEXT NOT NULL,
    books_used INTEGER NOT NULL,
    max_book_update TEXT
);
CREATE TABLE IF NOT EXISTS feed_stats (
    id INTEGER PRIMARY KEY,
    computed_at TEXT NOT NULL,
    feed TEXT NOT NULL,
    lead_p50_h REAL NOT NULL,
    lead_p90_h REAL NOT NULL,
    pulls_14d INTEGER NOT NULL,
    useful_pulls_14d INTEGER NOT NULL,
    provisional INTEGER NOT NULL,
    eligible INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS feed_stats_computed_at_feed
    ON feed_stats(computed_at, feed);
CREATE TABLE IF NOT EXISTS feed_pulls (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    feed TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    candidates INTEGER NOT NULL,
    gate_candidates INTEGER
);
CREATE INDEX IF NOT EXISTS feed_pulls_feed_created_at
    ON feed_pulls(feed, created_at);
CREATE TABLE IF NOT EXISTS feed_skips (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    feed TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS feed_skips_feed_created_at
    ON feed_skips(feed, created_at);
CREATE TABLE IF NOT EXISTS reference_quotes (
    id INTEGER PRIMARY KEY,
    event_ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    source TEXT NOT NULL,
    mid TEXT NOT NULL,
    bid TEXT,
    ask TEXT,
    market_ref TEXT,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reference_quotes_event_time
    ON reference_quotes(event_ticker, source, fetched_at);
CREATE TABLE IF NOT EXISTS reference_unmatched (
    id INTEGER PRIMARY KEY,
    event_ticker TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    unknown_names TEXT,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orderbook_snapshots (
    id INTEGER PRIMARY KEY,
    ticker TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    yes_levels TEXT NOT NULL,
    no_levels TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS orderbook_snapshots_ticker_time
    ON orderbook_snapshots(ticker, fetched_at);
CREATE TABLE IF NOT EXISTS pull_plan (
    id INTEGER PRIMARY KEY,
    event_ticker TEXT NOT NULL,
    feed TEXT NOT NULL,
    target TEXT NOT NULL,
    kickoff TEXT NOT NULL,
    target_at TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    priority INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'planned',
    credits REAL NOT NULL DEFAULT 0,
    planned_at TEXT NOT NULL,
    pulled_at TEXT,
    budget_blocked_at TEXT,
    UNIQUE(event_ticker, target)
);
CREATE INDEX IF NOT EXISTS pull_plan_status_window ON pull_plan(status, window_start);
CREATE TABLE IF NOT EXISTS measure_pulls (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    feed TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    target TEXT NOT NULL,
    kickoff TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS odds_pacer_state (
    id INTEGER PRIMARY KEY CHECK(id=1),
    carry REAL NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cadence_days (
    day TEXT PRIMARY KEY,
    static_w REAL,
    dyn_count INTEGER,
    dyn_json TEXT,
    blended_w REAL,
    budget REAL,
    pulled INTEGER NOT NULL DEFAULT 0,
    feeds_json TEXT,
    mode TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credit_gaps (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    api_used INTEGER NOT NULL,
    ledger_used INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS odds_triggers (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    feed TEXT NOT NULL,
    ticker TEXT NOT NULL,
    ask TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('planned','pulled','skipped'))
);
CREATE INDEX IF NOT EXISTS odds_triggers_move_lookup
    ON odds_triggers(feed, ticker, ask, created_at);
CREATE INDEX IF NOT EXISTS odds_triggers_created_status
    ON odds_triggers(created_at, status);
CREATE TABLE IF NOT EXISTS blocks (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    rules_version TEXT,
    strategy TEXT,
    ticker TEXT,
    event_ticker TEXT,
    reason TEXT NOT NULL,
    detail TEXT,
    position_key TEXT
);
CREATE TABLE IF NOT EXISTS edge_reviews (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    fair_prob TEXT NOT NULL,
    price TEXT NOT NULL,
    gross_edge TEXT NOT NULL,
    refetched_price TEXT,
    refetched_fair TEXT,
    confirmed INTEGER NOT NULL,
    whitelisted INTEGER NOT NULL,
    traded INTEGER NOT NULL,
    position_key TEXT
);
CREATE TABLE IF NOT EXISTS quote_snapshots (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    yes_bid TEXT,
    yes_ask TEXT,
    last_price TEXT,
    volume TEXT NOT NULL,
    open_interest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS market_snapshots (
    id INTEGER PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    series TEXT NOT NULL,
    yes_bid TEXT,
    yes_ask TEXT,
    yes_bid_size TEXT NOT NULL,
    yes_ask_size TEXT NOT NULL,
    last_price TEXT,
    open_interest TEXT NOT NULL,
    volume TEXT NOT NULL,
    expected_expiration TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS market_snapshots_ticker_fetched_at
    ON market_snapshots(ticker, fetched_at);
CREATE INDEX IF NOT EXISTS market_snapshots_event_ticker_fetched_at
    ON market_snapshots(event_ticker, fetched_at);
CREATE INDEX IF NOT EXISTS quote_snapshots_ticker_time
    ON quote_snapshots(ticker, created_at);
CREATE INDEX IF NOT EXISTS blocks_ticker_time ON blocks(ticker, created_at);
-- Part 2 ledger size control: one row per archive batch moved to the ledger-archive
-- release (src/prediction_bot/ledger_archive.py).
CREATE TABLE IF NOT EXISTS archive_log (
    day TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    gz_bytes INTEGER NOT NULL,
    rows_json TEXT NOT NULL,
    archived_at TEXT NOT NULL
);
-- Block counts (SUM(seen_count)) of archived blocks rows, so all-time counts survive.
CREATE TABLE IF NOT EXISTS blocks_rollup (
    day TEXT NOT NULL,
    reason TEXT NOT NULL,
    rules_version TEXT NOT NULL DEFAULT '',
    strategy TEXT NOT NULL DEFAULT '',
    n INTEGER NOT NULL,
    PRIMARY KEY (day, reason, rules_version, strategy)
);
CREATE TABLE IF NOT EXISTS closing_quotes (
    ticker TEXT NOT NULL,
    commence_time TEXT NOT NULL,
    t_minus_min INTEGER NOT NULL,
    yes_bid TEXT NOT NULL,
    yes_ask TEXT NOT NULL,
    mid TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (ticker, commence_time, t_minus_min)
);
CREATE TABLE IF NOT EXISTS clv_fetch_attempts (
    ticker TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    last_attempt_at TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clv_commence_attempts (
    table_name TEXT NOT NULL,
    row_id INTEGER NOT NULL,
    attempted_at TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (table_name, row_id)
);
CREATE TABLE IF NOT EXISTS shadow_decisions (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    rules_version TEXT,
    window TEXT NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    position_key TEXT,
    would_trade INTEGER NOT NULL,
    reason TEXT NOT NULL,
    fair TEXT,
    price TEXT,
    size TEXT,
    commence_time TEXT,
    clv_kalshi TEXT,
    clv_gameday TEXT,
    clv_exit TEXT,
    net_edge TEXT,
    clv_kalshi_bid TEXT,
    clv_status TEXT,
    commence_time_backfill TEXT,
    commence_source TEXT,
    tags TEXT
);
-- Final yes/no result of every tracked market, settled or not by the bot
-- (`pbot results-sync`, src/prediction_bot/results.py). Measurement only.
CREATE TABLE IF NOT EXISTS market_results (
    ticker TEXT PRIMARY KEY,
    event_ticker TEXT,
    result TEXT NOT NULL CHECK (result IN ('yes','no')),
    recorded_at TEXT NOT NULL
);
-- Lookups that gave no result yet: pending (not settled), void (finalized without a
-- yes/no result) or unavailable (Kalshi no longer serves the ticker). Never retried
-- once void or unavailable.
CREATE TABLE IF NOT EXISTS market_result_checks (
    ticker TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    misses INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT NOT NULL
);
-- Compact Kalshi price paths of settled games (`pbot paths-sync`, price_paths.py):
-- per phase (pre, in) one `mark` row per 5 minutes and one `max_bid` / `min_ask` row.
-- Moved out by the daily archive like other snapshots.
CREATE TABLE IF NOT EXISTS price_paths (
    id INTEGER PRIMARY KEY,
    ticker TEXT NOT NULL,
    phase TEXT NOT NULL,
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    yes_bid TEXT,
    yes_ask TEXT,
    trade_high TEXT,
    trade_low TEXT,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS price_paths_ticker_phase ON price_paths(ticker, phase, at);
CREATE TABLE IF NOT EXISTS price_path_fetches (
    ticker TEXT NOT NULL,
    phase TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    rows INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ticker, phase)
);
"""


@dataclass(frozen=True)
class Position:
    ticker: str
    side: OutcomeSide
    count: Decimal
    cost: Decimal  # dollars paid incl. fees
    fair_prob_avg: Decimal


@dataclass(frozen=True)
class PaperOrder:
    id: int
    created_at: datetime
    strategy: str
    rules_version: str
    ticker: str
    side: OutcomeSide
    position_key: str
    event_ticker: str
    price: Decimal
    size: Decimal
    fair: Decimal
    maker_fee: Decimal
    expires_at: datetime
    commence_time: datetime | None
    status: str
    status_at: datetime
    filled_at: datetime | None
    fill_rule: str | None
    cancel_reason: str | None
    tags: tuple[str, ...] | None


@dataclass(frozen=True)
class Prediction:
    created_at: str
    strategy: str
    ticker: str
    side: OutcomeSide
    limit_price: Decimal
    fair_prob: Decimal
    edge: Decimal
    size: Decimal
    rationale: str
    acted: bool
    result: OutcomeSide | None  # settled market outcome, None while open
    title: str = ""
    filled: bool = False  # a paper fill was recorded for this signal

    @property
    def won(self) -> bool | None:
        return None if self.result is None else self.result == self.side

    @property
    def summary(self) -> str:
        verb = "bought" if self.filled else "placed order" if self.acted else "would buy"
        return describe(
            self.title,
            self.ticker,
            self.strategy,
            self.side,
            self.limit_price,
            self.fair_prob,
            verb,
        )


@dataclass(frozen=True)
class Trade:
    """A paper fill, joined to the market's settlement once it resolves."""

    created_at: str
    strategy: str
    ticker: str
    side: OutcomeSide
    price: Decimal
    count: Decimal
    fee: Decimal
    fair_prob: Decimal
    result: OutcomeSide | None
    settled_at: str | None
    title: str = ""
    commence: str | None = None
    event_title: str | None = None
    rules_version: str | None = None

    @property
    def summary(self) -> str:
        return describe(
            self.title, self.ticker, self.strategy, self.side, self.price, self.fair_prob, "bought"
        )

    @property
    def cost(self) -> Decimal:
        return self.price * self.count + self.fee

    @property
    def pnl(self) -> Decimal | None:
        if self.result is None:
            return None
        payout = self.count if self.result == self.side else Decimal(0)
        return payout - self.cost


@dataclass(frozen=True)
class Run:
    ran_at: str
    strategies: str
    scanned: int
    signals: int
    filled: int
    settled: int
    cash: Decimal
    open_cost: Decimal


@dataclass(frozen=True)
class Performance:
    cash: Decimal
    starting_cash: Decimal
    open_positions: int
    open_cost: Decimal
    settled_count: int
    realized_pnl: Decimal
    fees_paid: Decimal
    wins: int
    brier_score: Decimal | None  # mean (fair_prob - outcome)^2 over settled fills
    market_brier_score: Decimal | None  # same using the price paid as the forecast


class Ledger:
    """SQLite-backed paper-trading book. Prices/cash are stored as Decimal strings."""

    def __init__(self, path: Path | str, starting_cash: Decimal) -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.executescript(SCHEMA)
        self.conn.execute("DROP INDEX IF EXISTS odds_triggers_move_unique")
        self.conn.execute("DROP INDEX IF EXISTS maker_shadow_position_key")
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS maker_shadow_position_key "
            "ON maker_shadow(position_key) WHERE status='open'"
        )
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS paper_orders_position_key_open "
            "ON paper_orders(position_key) WHERE status='open'"
        )
        for table, columns in {
            "signals": {
                "rules_version": "TEXT",
                "position_key": "TEXT",
                "event_ticker": "TEXT",
                "tags": "TEXT",
                "commence_time": "TEXT",
                "devig_json": "TEXT",
                "reference_source": "TEXT",
                "book_count": "INTEGER",
                "book_spread": "TEXT",
                "book_probs_json": "TEXT",
                "fair_pre_haircut": "TEXT",
                "fee_type": "TEXT",
                "fee_multiplier": "TEXT",
                "pull_plan_id": "INTEGER",
                "pull_source": "TEXT",
            },
            "fills": {
                "net_edge": "TEXT",
                "rules_version": "TEXT",
                "position_key": "TEXT",
                "event_ticker": "TEXT",
                "tags": "TEXT",
                "commence_time": "TEXT",
                "fee_model_version": "TEXT",
                "fee_paid": "TEXT",
                "clv_kalshi": "TEXT",
                "clv_gameday": "TEXT",
                "clv_exit": "TEXT",
                "clv_kalshi_bid": "TEXT",
                "line_move_since_entry": "TEXT",
                "clv_status": "TEXT",
                "commence_time_backfill": "TEXT",
                "commence_source": "TEXT",
                "injury_flag": "INTEGER",
                "injury_detail": "TEXT",
                "injury_source": "TEXT",
                "clv_sharp_close": "TEXT",
                "clv_sharp_source": "TEXT",
                "clv_sharp_close_shin": "TEXT",
                "clv_sharp_close_mult": "TEXT",
                "clv_polymarket": "TEXT",
                "pull_plan_id": "INTEGER",
                "pull_source": "TEXT",
                "commence_time_decision": "TEXT",
            },
            "odds_snapshots": {
                "max_book_update": "TEXT",
                "book_odds_json": "TEXT",
                "event_ticker": "TEXT",
            },
            "feed_pulls": {
                # Credits 2.2: a pull no primary strategy recorded (a shadow fetched it).
                "shadow_only": "INTEGER NOT NULL DEFAULT 0",
                "requests_last": "INTEGER",
                "gate_candidates": "INTEGER",
                "pull_plan_id": "INTEGER",
                "pull_source": "TEXT",
            },
            # v5 Phase 3-E: what each target is for and how it was satisfied.
            "pull_plan": {
                "source": "TEXT NOT NULL DEFAULT 'default'",
                "entry": "TEXT",
                "max_per_day": "INTEGER",
                "merged_into": "INTEGER",
                "candidates": "INTEGER",
                "gate_candidates": "INTEGER",
                "note": "TEXT",
            },
            # Credits 2.1: the day's cadence share already granted (before
            # rotation_share), so the day's slots sum to its target.
            "cadence_days": {"granted": "REAL NOT NULL DEFAULT 0"},
            # Credits 2.3: the ask move (dollars) that fired a move trigger.
            "odds_triggers": {"move": "TEXT"},
            "paper_orders": {"tags": "TEXT"},
            # Change-only writes: a repeat of the ticker's latest row updates last_seen_at
            # (and seen_count for blocks) instead of inserting.
            "blocks": {
                "position_key": "TEXT",
                "last_seen_at": "TEXT",
                "seen_count": "INTEGER NOT NULL DEFAULT 1",
            },
            "quote_snapshots": {"last_seen_at": "TEXT"},
            # Change-only injury rows: an unchanged entry moves last_seen_at.
            "injury_snapshots": {"last_seen_at": "TEXT"},
            "edge_reviews": {"position_key": "TEXT"},
            "runs": {
                "odds_used": "INTEGER",
                "odds_remaining": "INTEGER",
                "trigger_reason": "TEXT",
            },
            "shadow_decisions": {
                # Scoreboard: the side's Kalshi mid at decision time and whether the
                # model favoured the side (fair > mid).
                "mid": "TEXT",
                "model_side": "INTEGER",
                # Every devig method's fair for the side (PR 3).
                "devig_json": "TEXT",
                "clv_kalshi": "TEXT",
                "clv_gameday": "TEXT",
                "clv_exit": "TEXT",
                "net_edge": "TEXT",
                "clv_kalshi_bid": "TEXT",
                "clv_status": "TEXT",
                "commence_time_backfill": "TEXT",
                "commence_source": "TEXT",
                "tags": "TEXT",
                "clv_sharp_close": "TEXT",
                "clv_sharp_source": "TEXT",
                "clv_sharp_close_shin": "TEXT",
                "clv_sharp_close_mult": "TEXT",
                "ask_depth": "TEXT",
                "open_interest": "TEXT",
                "clv_polymarket": "TEXT",
                "pull_plan_id": "INTEGER",
                "pull_source": "TEXT",
                "commence_time_decision": "TEXT",
            },
            "execution_mode_log": {
                "queue_n": "INTEGER",
                "queue_mean": "TEXT",
                "queue_ci_low": "TEXT",
            },
            "maker_shadow": {
                "commence_time": "TEXT",
                "clv_kalshi": "TEXT",
                "clv_gameday": "TEXT",
                "rules_version": "TEXT",
                "fill_trade_through_at": "TEXT",
                "fill_optimistic_at": "TEXT",
                "scored_at": "TEXT",
                "score_attempts": "INTEGER NOT NULL DEFAULT 0",
                "score_status": "TEXT NOT NULL DEFAULT 'pending'",
                "cancel_reason": "TEXT",
                "clv_exit": "TEXT",
                "clv_kalshi_bid": "TEXT",
                "clv_sharp_close": "TEXT",
                "clv_sharp_source": "TEXT",
                "clv_sharp_close_shin": "TEXT",
                "clv_sharp_close_mult": "TEXT",
                "queue_ahead": "TEXT",
                "queue_source": "TEXT",
                "maker_price_rule": "TEXT",
                "fill_queue_at": "TEXT",
                "queue_status": "TEXT",
                "clv_status": "TEXT",
                "clv_polymarket": "TEXT",
                "commence_time_decision": "TEXT",
                # The quote at expires_at, copied before the archive removes the ticker's
                # quote_snapshots rows (maker_shadow_metrics reads it).
                "expiry_yes_bid": "TEXT",
                "expiry_yes_ask": "TEXT",
                "expiry_quote_at": "TEXT",
                # Maker shadow (PR 2): fill_at is the earlier of the queue fill and a
                # run-over; fill_rule says which ('queue', 'run_over'). origin is what
                # created the shadow; tags name the taker gates that would have blocked it.
                "fill_at": "TEXT",
                "fill_rule": "TEXT",
                "origin": "TEXT",
                "tags": "TEXT",
            },
        }.items():
            self._ensure_columns(self.conn, table, columns)
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS odds_snapshots_event_ticker "
            "ON odds_snapshots(event_ticker) WHERE event_ticker IS NOT NULL"
        )
        for table in ("fills", "maker_shadow", "shadow_decisions"):
            self.conn.execute(
                f"UPDATE {table} SET clv_kalshi_bid=clv_exit "
                "WHERE clv_kalshi_bid IS NULL AND clv_exit IS NOT NULL"
            )
        self.conn.commit()
        self._migrate_kickoffs()
        self._migrate_scoreboard()
        # Settings versions (settings_versions.py): additive column and stamping triggers.
        from prediction_bot import settings_versions

        settings_versions.ensure_schema(self.conn)
        self.starting_cash = starting_cash
        row = self.conn.execute("SELECT balance FROM cash WHERE id = 1").fetchone()
        if row is None:
            self.conn.execute("INSERT INTO cash (id, balance) VALUES (1, ?)", (str(starting_cash),))
            self.conn.commit()

    def _migrate_kickoffs(self) -> None:
        """`event_kickoffs` (one source of truth for kickoff times) and its one-time
        backfill from the existing odds snapshots."""
        from prediction_bot import kickoffs

        kickoffs.ensure_schema(self.conn)
        done = self.conn.execute(
            "SELECT 1 FROM kickoff_state WHERE key='migration:event_kickoffs'"
        ).fetchone()
        if done is not None:
            return
        # Latest pre-game snapshot per event_ticker (live snapshots never count).
        kickoffs.sync_snapshots(self.conn)
        # KXMLSGAME-26NOV01VANSEA predates event linking, so no snapshot can correct it:
        # 8 rows were stored with a 21:30Z kickoff (real kickoff 20:30Z) and so were
        # scored an hour into the game. Keep their numbers, take them out of reports.
        self.conn.execute(
            "UPDATE shadow_decisions SET clv_status='kickoff_mismatch' "
            "WHERE ticker LIKE 'KXMLSGAME-26NOV01VANSEA-%' AND clv_status='ok' "
            "AND COALESCE(commence_time,commence_time_backfill)='2026-11-01T21:30:00+00:00'"
        )
        self.conn.execute(
            "INSERT INTO kickoff_state (key,value) VALUES ('migration:event_kickoffs',?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.conn.commit()

    SCOREBOARD_MIGRATIONS = (
        "scoreboard:model_side_backfill",
        "scoreboard:polymarket_non_mls",
        "scoreboard:line_move_legacy",
    )
    LINE_MOVE_LEGACY_TAG = "legacy_double_mid"
    MODEL_SIDE_BACKFILL_WINDOW = timedelta(minutes=5)

    def _migrate_scoreboard(self) -> None:
        """One-time data fixes for the scoreboard (each runs once, logged in
        `ledger_migrations`):

        - model_side_backfill: fill shadow_decisions.mid/model_side from the nearest
          market_snapshots row within 5 minutes of the decision; rows without one stay NULL.
        - polymarket_non_mls: Polymarket matching took spread/puck-line markets for NHL and
          NBA, so every non-MLS clv_polymarket is cleared and its reference_quotes deleted.
        - line_move_legacy: line_move_follower rows written before the fix were recorded by
          both loops and priced at the mid; tag them so reports leave them out.
        """
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS ledger_migrations "
            "(key TEXT PRIMARY KEY, applied_at TEXT NOT NULL, detail TEXT)"
        )
        done = {str(r[0]) for r in self.conn.execute("SELECT key FROM ledger_migrations")}
        for key in self.SCOREBOARD_MIGRATIONS:
            if key in done:
                continue
            if key == "scoreboard:model_side_backfill":
                detail = str(self.backfill_model_side())
            elif key == "scoreboard:polymarket_non_mls":
                cleared = 0
                for table in ("fills", "shadow_decisions", "maker_shadow"):
                    cleared += self.conn.execute(
                        f"UPDATE {table} SET clv_polymarket=NULL "
                        "WHERE clv_polymarket IS NOT NULL AND ticker NOT LIKE 'KXMLSGAME-%'"
                    ).rowcount
                deleted = self.conn.execute(
                    "DELETE FROM reference_quotes WHERE source='polymarket' "
                    "AND event_ticker NOT LIKE 'KXMLSGAME-%'"
                ).rowcount
                detail = f"cleared={cleared} deleted={deleted}"
            else:
                tag = self.LINE_MOVE_LEGACY_TAG
                detail = str(
                    self.conn.execute(
                        "UPDATE shadow_decisions SET tags=CASE WHEN tags IS NULL OR tags='' "
                        "THEN ? ELSE tags || ',' || ? END "
                        "WHERE reason='line_move_follower' "
                        "AND (',' || COALESCE(tags,'') || ',') NOT LIKE ?",
                        (tag, tag, f"%,{tag},%"),
                    ).rowcount
                )
            self.conn.execute(
                "INSERT INTO ledger_migrations (key,applied_at,detail) VALUES (?,?,?)",
                (key, datetime.now(timezone.utc).isoformat(), detail),
            )
            self.conn.commit()

    def backfill_model_side(self, archives: Sequence[Path] = ()) -> int:
        """Set mid/model_side on shadow_decisions rows that lack them, from the
        market_snapshots row nearest the decision within 5 minutes. `archives` are
        archive databases (ledger_archive) whose market_snapshots are searched too, for
        rows whose snapshots the daily archive has already moved out. Returns rows set.
        """
        rows = self.conn.execute(
            "SELECT id,created_at,ticker,side,fair FROM shadow_decisions "
            "WHERE mid IS NULL AND fair IS NOT NULL"
        ).fetchall()
        window = self.MODEL_SIDE_BACKFILL_WINDOW
        parsed: list[tuple[int, datetime, str, str, Decimal]] = []
        for row_id, created_at, ticker, side, raw_fair in rows:
            try:
                parsed.append(
                    (
                        int(row_id),
                        self._utc(datetime.fromisoformat(str(created_at))),
                        str(ticker),
                        str(side),
                        Decimal(str(raw_fair)),
                    )
                )
            except (ValueError, ArithmeticError):
                continue
        nearest: dict[int, tuple[timedelta, Decimal]] = {}

        def search(schema: str) -> None:
            sql = (
                f"SELECT fetched_at,yes_bid,yes_ask FROM {schema}.market_snapshots "
                "WHERE ticker=? AND fetched_at>=? AND fetched_at<=? "
                "AND yes_bid IS NOT NULL AND yes_ask IS NOT NULL"
            )
            for row_id, at, ticker, _side, _fair in parsed:
                for fetched_at, raw_bid, raw_ask in self.conn.execute(
                    sql, (ticker, (at - window).isoformat(), (at + window).isoformat())
                ):
                    try:
                        gap = abs(self._utc(datetime.fromisoformat(str(fetched_at))) - at)
                        yes_mid = (Decimal(str(raw_bid)) + Decimal(str(raw_ask))) / 2
                    except (ValueError, ArithmeticError):
                        continue
                    best = nearest.get(row_id)
                    if gap <= window and (best is None or gap < best[0]):
                        nearest[row_id] = (gap, yes_mid)

        search("main")
        for archive in archives:
            self.conn.execute("ATTACH DATABASE ? AS snap_archive", (str(archive),))
            try:
                tables = {
                    str(r[0])
                    for r in self.conn.execute(
                        "SELECT name FROM snap_archive.sqlite_master WHERE type='table'"
                    )
                }
                if "market_snapshots" in tables:
                    search("snap_archive")
            finally:
                self.conn.execute("DETACH DATABASE snap_archive")
        updated = 0
        for row_id, _at, _ticker, side, fair in parsed:
            found = nearest.get(row_id)
            if found is None:
                continue
            mid = found[1] if side == "yes" else Decimal(1) - found[1]
            self.conn.execute(
                "UPDATE shadow_decisions SET mid=?, model_side=? WHERE id=?",
                (str(mid), 1 if fair > mid else 0, row_id),
            )
            updated += 1
        self.conn.commit()
        return updated

    ARCHIVE_BACKFILL_KEY = "scoreboard:model_side_archive_backfill"

    def archive_backfill_done(self) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM ledger_migrations WHERE key=?", (self.ARCHIVE_BACKFILL_KEY,)
            ).fetchone()
            is not None
        )

    def mark_archive_backfill_done(self, detail: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO ledger_migrations (key,applied_at,detail) VALUES (?,?,?)",
            (self.ARCHIVE_BACKFILL_KEY, datetime.now(timezone.utc).isoformat(), detail),
        )
        self.conn.commit()

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
        existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, column_type in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")
        conn.commit()

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )

    @classmethod
    def _timestamp_param(cls, value: datetime) -> str:
        return cls._utc(value).replace(tzinfo=None).isoformat()

    def get_series_fee(self, series_ticker: str) -> tuple[str, Decimal, datetime] | None:
        row = self.conn.execute(
            "SELECT fee_type, fee_multiplier, fetched_at FROM series_fees WHERE series_ticker=?",
            (series_ticker,),
        ).fetchone()
        if row is None:
            return None
        fetched_at = datetime.fromisoformat(str(row[2]))
        return str(row[0]), Decimal(str(row[1])), self._utc(fetched_at)

    def save_series_fee(
        self, series_ticker: str, fee_type: str, multiplier: Decimal, fetched_at: datetime
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO series_fees"
            " (series_ticker, fee_type, fee_multiplier, fetched_at) VALUES (?,?,?,?)",
            (series_ticker, fee_type, str(multiplier), self._utc(fetched_at).isoformat()),
        )
        self.conn.commit()

    def v2_total_open_cost(self, include_v3: bool = False) -> Decimal:
        versions = "IN ('v2','v3')" if include_v3 else "='v2'"
        rows = self.conn.execute(
            "SELECT f.price, f.count, f.fee FROM fills f LEFT JOIN settlements s"
            f" ON s.ticker=f.ticker WHERE s.ticker IS NULL AND f.rules_version {versions}"
        )
        fills_cost = sum(
            (Decimal(price) * Decimal(count) + Decimal(fee) for price, count, fee in rows),
            Decimal(0),
        )
        if not include_v3:
            return fills_cost
        return fills_cost + self.paper_order_reserved_cost(include_lane=False)

    def v2_new_risk_since(self, since: datetime, include_v3: bool = False) -> Decimal:
        versions = "IN ('v2','v3')" if include_v3 else "='v2'"
        rows = self.conn.execute(
            f"SELECT price, count, fee FROM fills WHERE rules_version {versions}"
            " AND created_at >= ?",
            (self._utc(since).isoformat(),),
        )
        fills_cost = sum(
            (Decimal(price) * Decimal(count) + Decimal(fee) for price, count, fee in rows),
            Decimal(0),
        )
        if not include_v3:
            return fills_cost
        orders = self.conn.execute(
            "SELECT price,size,maker_fee FROM paper_orders WHERE status='open' "
            "AND rules_version='v3' AND created_at>=?",
            (self._utc(since).isoformat(),),
        )
        return fills_cost + sum(
            (Decimal(price) * Decimal(size) + Decimal(fee) for price, size, fee in orders),
            Decimal(0),
        )

    def record_reference_quote(
        self,
        event_ticker: str,
        outcome: str,
        source: str,
        mid: Decimal,
        bid: Decimal | None,
        ask: Decimal | None,
        market_ref: str | None,
        at: datetime,
    ) -> None:
        """One second-venue mid for an outcome (`side` holds the outcome id)."""
        self.conn.execute(
            "INSERT INTO reference_quotes (event_ticker,side,source,mid,bid,ask,market_ref,"
            "fetched_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                event_ticker,
                outcome,
                source,
                str(mid),
                None if bid is None else str(bid),
                None if ask is None else str(ask),
                market_ref,
                self._utc(at).isoformat(),
            ),
        )
        self.conn.commit()

    def record_reference_unmatched(
        self, event_ticker: str, source: str, reason: str, unknown_names: str, at: datetime
    ) -> None:
        """Log a tracked event a reference venue could not be matched to (once a day)."""
        day = self._utc(at).date().isoformat()
        exists = self.conn.execute(
            "SELECT 1 FROM reference_unmatched WHERE event_ticker=? AND source=? "
            "AND substr(seen_at,1,10)=?",
            (event_ticker, source, day),
        ).fetchone()
        if exists is None:
            self.conn.execute(
                "INSERT INTO reference_unmatched (event_ticker,source,reason,unknown_names,"
                "seen_at) VALUES (?,?,?,?,?)",
                (event_ticker, source, reason, unknown_names or None, self._utc(at).isoformat()),
            )
            self.conn.commit()

    # A depth snapshot older than this when a shadow is placed is not its queue.
    # Older than this, the quote seen when the shadow was placed is the better queue.
    ORDERBOOK_QUEUE_MAX_AGE = timedelta(minutes=5)

    def record_orderbook_snapshot(
        self,
        ticker: str,
        levels: Mapping[str, Sequence[tuple[Decimal, Decimal]]],
        at: datetime,
    ) -> None:
        def dump(side: str) -> str:
            return json.dumps([[str(p), str(n)] for p, n in levels.get(side, ())])

        self.conn.execute(
            "INSERT INTO orderbook_snapshots (ticker,fetched_at,yes_levels,no_levels) "
            "VALUES (?,?,?,?)",
            (ticker, self._utc(at).isoformat(), dump("yes"), dump("no")),
        )
        self.conn.commit()

    def latest_orderbook(
        self, ticker: str, at: datetime, max_age: timedelta | None = None
    ) -> dict[str, list[tuple[Decimal, Decimal]]] | None:
        """The newest depth snapshot at or before `at` (within `max_age` when given)."""
        params: list[str] = [ticker, self._utc(at).isoformat()]
        sql = (
            "SELECT yes_levels,no_levels FROM orderbook_snapshots WHERE ticker=? AND fetched_at<=?"
        )
        if max_age is not None:
            sql += " AND fetched_at>=?"
            params.append(self._utc(at - max_age).isoformat())
        sql += " ORDER BY fetched_at DESC,id DESC LIMIT 1"
        row = self.conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return {
            side: [(Decimal(p), Decimal(n)) for p, n in json.loads(str(raw))]
            for side, raw in (("yes", row[0]), ("no", row[1]))
        }

    @staticmethod
    def queue_at_price(
        levels: Mapping[str, Sequence[tuple[Decimal, Decimal]]], side: str, price: Decimal
    ) -> Decimal:
        """Contracts displayed at `price` on our side; 0 when the price improves the book."""
        book = levels.get(side, ())
        if not book or price > max(p for p, _n in book):
            return Decimal(0)
        return sum((n for p, n in book if p == price), Decimal(0))

    def record_maker_shadows(self, candidates: Sequence[MakerShadowCandidate]) -> int:
        inserted = 0
        for shadow in candidates:
            queue_ahead, queue_source = (
                shadow.queue_ahead,
                ("quote" if shadow.queue_ahead is not None else None),
            )
            levels = self.latest_orderbook(
                shadow.ticker, shadow.created_at, self.ORDERBOOK_QUEUE_MAX_AGE
            )
            if levels is not None:
                queue_ahead = self.queue_at_price(levels, shadow.side.value, shadow.price)
                queue_source = "orderbook"
            try:
                self.conn.execute(
                    "INSERT INTO maker_shadow (created_at, ticker, side, position_key, price,"
                    " size, fair, maker_fee, status, status_at, trade_through_at, event_ticker,"
                    " expires_at, commence_time, rules_version, queue_ahead, queue_source,"
                    " maker_price_rule, origin, tags) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self._utc(shadow.created_at).isoformat(),
                        shadow.ticker,
                        shadow.side.value,
                        shadow.position_key,
                        str(shadow.price),
                        str(shadow.size),
                        str(shadow.fair),
                        str(shadow.maker_fee),
                        "open",
                        self._utc(shadow.created_at).isoformat(),
                        None,
                        shadow.event_ticker,
                        self._utc(shadow.expires_at).isoformat(),
                        self._utc(shadow.commence_time).isoformat()
                        if shadow.commence_time
                        else None,
                        shadow.rules_version,
                        None if queue_ahead is None else str(queue_ahead),
                        queue_source,
                        shadow.maker_price_rule,
                        shadow.origin,
                        ",".join(shadow.tags) if shadow.tags else None,
                    ),
                )
            except sqlite3.IntegrityError:
                continue
            inserted += 1
        self.conn.commit()
        return inserted

    def update_maker_shadows(
        self,
        updates: Sequence[MakerShadowUpdate],
        v3_cancel_move: Decimal = Decimal("0.01"),
    ) -> int:
        by_contract = {(update.ticker, update.side): update for update in updates}
        rows = self.conn.execute(
            "SELECT id, ticker, side, price, size, maker_fee, status_at, expires_at,"
            " trade_through_at, fair, rules_version"
            " FROM maker_shadow WHERE status='open'"
        ).fetchall()
        changed = 0
        for row in rows:
            (
                shadow_id,
                ticker,
                side_text,
                price_text,
                size_text,
                fee_text,
                previous_status_at,
                expires_text,
                through,
                previous_fair_text,
                rules_version,
            ) = row
            side = OutcomeSide(side_text)
            update = by_contract.get((str(ticker), side))
            if update is None:
                continue
            price = Decimal(price_text)
            status = "open"
            cancel_reason: str | None = None
            if update.at >= self._utc(datetime.fromisoformat(str(expires_text))):
                status = "expired"
            elif update.ask is not None and update.ask <= price:
                status = "filled"
            elif update.fair is not None:
                size = Decimal(size_text)
                per_contract_fee = Decimal(fee_text) / size if size else Decimal(0)
                if (
                    rules_version == "v3"
                    and previous_fair_text is not None
                    and Decimal(str(previous_fair_text)) - update.fair > v3_cancel_move
                ):
                    status = "cancelled"
                    cancel_reason = "adverse_move"
                elif update.fair - price - per_contract_fee < 0:
                    status = "cancelled"
                    cancel_reason = "edge_gone"
            side_last = (
                update.last_price
                if side is OutcomeSide.yes or update.last_price is None
                else Decimal(1) - update.last_price
            )
            trade_through_at = through
            if side_last is not None and side_last <= price and trade_through_at is None:
                trade_through_at = self._utc(update.at).isoformat()
            status_at = self._utc(update.at).isoformat()
            self.conn.execute(
                "UPDATE maker_shadow SET status=?, status_at=?, trade_through_at=?,"
                "cancel_reason=? WHERE id=?",
                (
                    status,
                    status_at if status != "open" else previous_status_at,
                    trade_through_at,
                    cancel_reason,
                    shadow_id,
                ),
            )
            changed += 1
        self.conn.commit()
        return changed

    def record_maker_shadow_score(
        self,
        shadow_id: int,
        *,
        scored_at: datetime,
        trade_through_at: datetime | None,
        optimistic_at: datetime | None,
        status: str,
        queue_at: datetime | None = None,
        queue_status: str | None = None,
        fill_at: datetime | None = None,
        fill_rule: str | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE maker_shadow SET fill_trade_through_at=?,fill_optimistic_at=?,"
            "scored_at=?,score_attempts=score_attempts+1,score_status=?,"
            "fill_queue_at=?,queue_status=COALESCE(?,queue_status),fill_at=?,fill_rule=? "
            "WHERE id=?",
            (
                None if trade_through_at is None else self._utc(trade_through_at).isoformat(),
                None if optimistic_at is None else self._utc(optimistic_at).isoformat(),
                self._utc(scored_at).isoformat(),
                status,
                None if queue_at is None else self._utc(queue_at).isoformat(),
                queue_status,
                None if fill_at is None else self._utc(fill_at).isoformat(),
                fill_rule,
                shadow_id,
            ),
        )
        self.conn.commit()

    @staticmethod
    def _paper_order_from_row(row: tuple[object, ...]) -> PaperOrder:
        return PaperOrder(
            id=int(str(row[0])),
            created_at=datetime.fromisoformat(str(row[1])),
            strategy=str(row[2]),
            rules_version=str(row[3]),
            ticker=str(row[4]),
            side=OutcomeSide(str(row[5])),
            position_key=str(row[6]),
            event_ticker=str(row[7]),
            price=Decimal(str(row[8])),
            size=Decimal(str(row[9])),
            fair=Decimal(str(row[10])),
            maker_fee=Decimal(str(row[11])),
            expires_at=datetime.fromisoformat(str(row[12])),
            commence_time=datetime.fromisoformat(str(row[13])) if row[13] else None,
            status=str(row[14]),
            status_at=datetime.fromisoformat(str(row[15])),
            filled_at=datetime.fromisoformat(str(row[16])) if row[16] else None,
            fill_rule=None if row[17] is None else str(row[17]),
            cancel_reason=None if row[18] is None else str(row[18]),
            tags=tuple(sorted(str(row[19]).split(","))) if row[19] else None,
        )

    @staticmethod
    def _paper_order_select() -> str:
        return (
            "id,created_at,strategy,rules_version,ticker,side,position_key,event_ticker,"
            "price,size,fair,maker_fee,expires_at,commence_time,status,status_at,filled_at,"
            "fill_rule,cancel_reason,tags"
        )

    def record_paper_order(
        self, signal: Signal, price: Decimal, maker_fee: Decimal, expires_at: datetime
    ) -> int:
        if signal.position_key is None or signal.event_ticker is None:
            raise ValueError("paper maker orders require position_key and event_ticker")
        now = self._utc(signal.created_at).isoformat()
        cur = self.conn.execute(
            "INSERT INTO paper_orders (created_at,strategy,rules_version,ticker,side,position_key,"
            "event_ticker,price,size,fair,maker_fee,expires_at,commence_time,status,status_at,"
            "tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?)",
            (
                now,
                signal.strategy,
                signal.rules_version or "v3",
                signal.ticker,
                signal.side.value,
                signal.position_key,
                signal.event_ticker,
                str(price),
                str(signal.size),
                str(signal.fair_prob),
                str(maker_fee),
                self._utc(expires_at).isoformat(),
                self._utc(signal.commence_time).isoformat() if signal.commence_time else None,
                now,
                ",".join(sorted(signal.tags)) if signal.tags else None,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def open_paper_orders(self) -> list[PaperOrder]:
        rows = self.conn.execute(
            f"SELECT {self._paper_order_select()} FROM paper_orders WHERE status='open' "
            "ORDER BY created_at,id"
        ).fetchall()
        return [self._paper_order_from_row(row) for row in rows]

    def record_execution_mode(
        self,
        *,
        rules_version: str,
        requested: str,
        resolved: str,
        reason: str,
        taker_n: int,
        taker_mean: Decimal | None,
        taker_ci_low: Decimal | None,
        maker_scored: int,
        maker_clv_n: int,
        maker_mean: Decimal | None,
        created_at: datetime | None = None,
        queue_n: int | None = None,
        queue_mean: Decimal | None = None,
        queue_ci_low: Decimal | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO execution_mode_log (created_at,rules_version,requested,resolved,reason,"
            "taker_n,taker_mean,taker_ci_low,maker_scored,maker_clv_n,maker_mean,"
            "queue_n,queue_mean,queue_ci_low) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(created_at or datetime.now(timezone.utc)).isoformat(),
                rules_version,
                requested,
                resolved,
                reason,
                taker_n,
                None if taker_mean is None else str(taker_mean),
                None if taker_ci_low is None else str(taker_ci_low),
                maker_scored,
                maker_clv_n,
                None if maker_mean is None else str(maker_mean),
                queue_n,
                None if queue_mean is None else str(queue_mean),
                None if queue_ci_low is None else str(queue_ci_low),
            ),
        )
        self.conn.commit()

    def latest_execution_mode(self) -> dict[str, object] | None:
        row = self.conn.execute(
            "SELECT id,created_at,rules_version,requested,resolved,reason,taker_n,taker_mean,"
            "taker_ci_low,maker_scored,maker_clv_n,maker_mean "
            "FROM execution_mode_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "created_at": row[1],
            "rules_version": row[2],
            "requested": row[3],
            "resolved": row[4],
            "reason": row[5],
            "taker_n": row[6],
            "taker_mean": row[7],
            "taker_ci_low": row[8],
            "maker_scored": row[9],
            "maker_clv_n": row[10],
            "maker_mean": row[11],
        }

    def latest_paper_order(self, position_key: str) -> PaperOrder | None:
        row = self.conn.execute(
            f"SELECT {self._paper_order_select()} FROM paper_orders "
            "WHERE position_key=? ORDER BY id DESC LIMIT 1",
            (position_key,),
        ).fetchone()
        return None if row is None else self._paper_order_from_row(row)

    def has_open_paper_order(self, position_key: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM paper_orders WHERE position_key=? AND status='open' LIMIT 1",
                (position_key,),
            ).fetchone()
            is not None
        )

    def paper_order_reserved_cost(self, include_lane: bool = True) -> Decimal:
        """Cash held back for open paper orders. `include_lane=False` leaves out the
        underdog lane's orders, which v3's own risk caps do not count."""
        lane = "" if include_lane else f" AND NOT ({lane_fill_sql()})"
        # The sharp lane is outside v3's caps too; a no-cash order reserves nothing.
        lane += "" if include_lane else f" AND NOT ({sharp_lane_sql()})"
        lane += f" AND NOT ({no_cash_sql()})"
        rows = self.conn.execute(
            f"SELECT price,size,maker_fee FROM paper_orders WHERE status='open'{lane}"
        ).fetchall()
        return sum(
            (Decimal(price) * Decimal(size) + Decimal(fee) for price, size, fee in rows),
            Decimal(0),
        )

    def available_cash(self, include_v3: bool = False) -> Decimal:
        reserved = self.paper_order_reserved_cost() if include_v3 else Decimal(0)
        return max(Decimal(0), self.cash - reserved)

    def cancel_paper_order(self, order_id: int, at: datetime, reason: str) -> bool:
        cursor = self.conn.execute(
            "UPDATE paper_orders SET status='cancelled',status_at=?,cancel_reason=? "
            "WHERE id=? AND status='open'",
            (self._utc(at).isoformat(), reason, order_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def expire_paper_order(self, order_id: int, at: datetime) -> bool:
        cursor = self.conn.execute(
            "UPDATE paper_orders SET status='expired',status_at=? WHERE id=? AND status='open'",
            (self._utc(at).isoformat(), order_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def update_paper_orders_for_fair(
        self,
        updates: Sequence[MakerShadowUpdate],
        cancel_move: Decimal,
    ) -> int:
        by_contract = {(update.ticker, update.side): update for update in updates}
        changed = 0
        for order in self.open_paper_orders():
            if UNDERDOG_LANE_TAG in (order.tags or ()):
                continue  # priced from the book consensus, not the v3 sharp fair
            if SHARP_LANE_TAG in (order.tags or ()):
                continue  # the sharp lane pulls its own orders (edge_gone)
            update = by_contract.get((order.ticker, order.side))
            if update is None or update.fair is None:
                continue
            reason: str | None = None
            if order.fair - update.fair > cancel_move:
                reason = "adverse_move"
            elif update.fair - order.price - order.maker_fee / order.size < 0:
                reason = "edge_gone"
            if reason is not None and self.cancel_paper_order(order.id, update.at, reason):
                changed += 1
        return changed

    def fill_paper_order(
        self,
        order_id: int,
        filled_at: datetime,
        fill_rule: str = "trade_through",
    ) -> bool:
        row = self.conn.execute(
            f"SELECT {self._paper_order_select()} FROM paper_orders WHERE id=? AND status='open'",
            (order_id,),
        ).fetchone()
        if row is None:
            return False
        order = self._paper_order_from_row(row)
        if self.conn.execute(
            "SELECT 1 FROM settlements WHERE ticker = ?", (order.ticker,)
        ).fetchone():
            # settle() runs once per ticker; a fill booked afterwards would never be paid.
            self.cancel_paper_order(order.id, filled_at, "market_settled")
            return False
        net_edge = (
            order.fair - order.price - order.maker_fee / order.size if order.size > 0 else None
        )
        if NO_CASH_TAG in (order.tags or ()):
            return self._fill_no_cash_order(order, filled_at, fill_rule, net_edge)
        cost = order.price * order.size + order.maker_fee
        if cost > self.cash:
            return False
        stamp = self._utc(filled_at).isoformat()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "INSERT INTO fills (created_at,strategy,ticker,side,price,count,fee,fair_prob,"
                "net_edge,rules_version,position_key,event_ticker,tags,commence_time,"
                "fee_model_version,fee_paid) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    stamp,
                    order.strategy,
                    order.ticker,
                    order.side.value,
                    str(order.price),
                    str(order.size),
                    str(order.maker_fee),
                    str(order.fair),
                    str(net_edge) if net_edge is not None else None,
                    order.rules_version,
                    order.position_key,
                    order.event_ticker,
                    ",".join(sorted({"maker", *(order.tags or ())})),
                    self._utc(order.commence_time).isoformat() if order.commence_time else None,
                    FEE_MODEL_VERSION,
                    str(order.maker_fee),
                ),
            )
            self._set_cash(self.cash - cost)
            self.conn.execute(
                "UPDATE paper_orders SET status='filled',status_at=?,filled_at=?,fill_rule=? "
                "WHERE id=? AND status='open'",
                (stamp, stamp, fill_rule, order.id),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return True

    def _fill_no_cash_order(
        self,
        order: PaperOrder,
        filled_at: datetime,
        fill_rule: str,
        net_edge: Decimal | None,
    ) -> bool:
        """Book a no-cash order's fill in `shadow_decisions`: graded like a fill, but it
        moves no cash, opens no position and never counts toward PnL. The underdog lane's
        orders keep its own reason; any other strategy's (a switched-off cohort's, see
        cohort_switch.py) are booked under `cohort_nocash`."""
        stamp = self._utc(filled_at).isoformat()
        reason = (
            UNDERDOG_LANE_NOCASH_REASON
            if order.strategy == UNDERDOG_LANE_STRATEGY
            else COHORT_NOCASH_REASON
        )
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,"
                "side,position_key,would_trade,reason,fair,price,size,commence_time,net_edge,"
                "tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    stamp,
                    order.rules_version,
                    decision_window(filled_at, order.commence_time),
                    order.strategy,
                    order.ticker,
                    order.side.value,
                    order.position_key,
                    1,
                    reason,
                    str(order.fair),
                    str(order.price),
                    str(order.size),
                    self._utc(order.commence_time).isoformat() if order.commence_time else None,
                    str(net_edge) if net_edge is not None else None,
                    ",".join(sorted({"maker", *(order.tags or ())})),
                ),
            )
            self.conn.execute(
                "UPDATE paper_orders SET status='filled',status_at=?,filled_at=?,fill_rule=? "
                "WHERE id=? AND status='open'",
                (stamp, stamp, fill_rule, order.id),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return True

    def record_underdog_lane_nocash_fill(self, sig: Signal, fee: Decimal) -> None:
        """Shadow mode: a lane pick bought at the ask, booked without cash (see
        `_fill_no_cash_order`). `net_edge` is fair - price - fee per contract."""
        if sig.position_key is None or sig.event_ticker is None or sig.size <= 0:
            raise ValueError("lane entries require position_key, event_ticker and a size")
        self.conn.execute(
            "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,side,"
            "position_key,would_trade,reason,fair,price,size,commence_time,net_edge,tags,"
            "mid,model_side,devig_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(sig.created_at).isoformat(),
                UNDERDOG_LANE_RULES,
                decision_window(sig.created_at, sig.commence_time),
                sig.strategy,
                sig.ticker,
                sig.side.value,
                sig.position_key,
                1,
                UNDERDOG_LANE_NOCASH_REASON,
                str(sig.fair_prob),
                str(sig.limit_price),
                str(sig.size),
                self._utc(sig.commence_time).isoformat() if sig.commence_time else None,
                str(sig.fair_prob - sig.limit_price - fee / sig.size),
                ",".join(sorted(sig.tags)) if sig.tags else None,
                *self._model_side_values(sig),
                sig.devig_json,
            ),
        )
        self.conn.commit()

    def record_cohort_nocash_fill(
        self, sig: Signal, price: Decimal, fee: Decimal, rules_version: str
    ) -> None:
        """A switched-off cohort's entry bought at `price` (cohort_switch.py): booked in
        `shadow_decisions` under `cohort_nocash`, graded like a fill, no cash moves."""
        if sig.size <= 0:
            raise ValueError("a no-cash entry needs a size")
        tags = ",".join(sorted({*(sig.tags or ()), NO_CASH_TAG, COHORT_NOCASH_TAG}))
        self.conn.execute(
            "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,side,"
            "position_key,would_trade,reason,fair,price,size,commence_time,net_edge,tags,"
            "mid,model_side,devig_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(sig.created_at).isoformat(),
                rules_version,
                decision_window(sig.created_at, sig.commence_time),
                sig.strategy,
                sig.ticker,
                sig.side.value,
                sig.position_key,
                1,
                COHORT_NOCASH_REASON,
                str(sig.fair_prob),
                str(price),
                str(sig.size),
                self._utc(sig.commence_time).isoformat() if sig.commence_time else None,
                str(sig.fair_prob - price - fee / sig.size),
                tags,
                *self._model_side_values(sig),
                sig.devig_json,
            ),
        )
        self.conn.commit()

    def cohort_nocash_held(self, position_key: str) -> bool:
        """Whether a switched-off cohort's entry for this position was already booked."""
        row = self.conn.execute(
            "SELECT 1 FROM shadow_decisions WHERE reason=? AND position_key=? LIMIT 1",
            (COHORT_NOCASH_REASON, position_key),
        ).fetchone()
        return row is not None

    def underdog_lane_nocash_held(self, event_ticker: str) -> bool:
        """Whether the lane's no-cash book already filled in this game."""
        prefix = self.underdog_lane_key(event_ticker, "")
        row = self.conn.execute(
            "SELECT 1 FROM shadow_decisions WHERE reason=? AND substr(position_key,1,?)=? LIMIT 1",
            (UNDERDOG_LANE_NOCASH_REASON, len(prefix), prefix),
        ).fetchone()
        return row is not None

    # ---- sharp lane ---------------------------------------------------------

    @staticmethod
    def sharp_lane_key(position_key: str) -> str:
        return f"{SHARP_LANE_KEY_PREFIX}{position_key}"

    def open_sharp_lane_orders(self) -> list[PaperOrder]:
        return [o for o in self.open_paper_orders() if SHARP_LANE_TAG in (o.tags or ())]

    def sharp_lane_event_state(self, event_ticker: str) -> str | None:
        """`held` once the sharp lane has filled in this game (settled or not: no
        re-entry), `resting` while one of its orders is open there, else None."""
        held = self.conn.execute(
            f"SELECT 1 FROM fills WHERE event_ticker=? AND {sharp_lane_sql()} LIMIT 1",
            (event_ticker,),
        ).fetchone()
        if held is None:
            # A switched-off cohort's no-cash entry holds the game too (no re-entry).
            held = self.conn.execute(
                "SELECT 1 FROM shadow_decisions WHERE reason=? AND strategy=? "
                "AND substr(ticker,1,?)=? LIMIT 1",
                (
                    COHORT_NOCASH_REASON,
                    SHARP_LANE_STRATEGY,
                    len(event_ticker) + 1,
                    f"{event_ticker}-",
                ),
            ).fetchone()
        if held is not None:
            return "held"
        resting = self.conn.execute(
            "SELECT 1 FROM paper_orders WHERE status='open' AND event_ticker=? "
            f"AND {sharp_lane_sql()} LIMIT 1",
            (event_ticker,),
        ).fetchone()
        return None if resting is None else "resting"

    def sharp_lane_open_cost(self) -> Decimal:
        """Cash tied up by the sharp lane: unsettled fills plus its resting orders."""
        fills = self.conn.execute(
            "SELECT f.price,f.count,f.fee FROM fills f LEFT JOIN settlements s "
            f"ON s.ticker=f.ticker WHERE s.ticker IS NULL AND {sharp_lane_sql('f')}"
        ).fetchall()
        total = sum(
            (Decimal(price) * Decimal(count) + Decimal(fee) for price, count, fee in fills),
            Decimal(0),
        )
        return total + sum(
            (
                o.price * o.size + o.maker_fee
                for o in self.open_sharp_lane_orders()
                if NO_CASH_TAG not in (o.tags or ())
            ),
            Decimal(0),
        )

    def has_sharp_lane_entry(self, event_ticker: str) -> bool:
        """Whether the sharp lane's instant-fill twin already holds a pick in this game."""
        prefix = f"{event_ticker}-"
        row = self.conn.execute(
            "SELECT 1 FROM shadow_decisions WHERE reason=? AND strategy=? AND "
            "substr(ticker,1,?)=? LIMIT 1",
            (SHARP_LANE_REASON, SHARP_LANE_STRATEGY, len(prefix), prefix),
        ).fetchone()
        return row is not None

    def record_sharp_lane_entry(self, sig: Signal, fee: Decimal) -> bool:
        """Log `sig` in the sharp lane's instant-fill twin: the game's first pick as if it
        had filled at its price at once. One per game; never touches cash.
        `net_edge` is fair - price - fee per contract."""
        if sig.position_key is None or sig.event_ticker is None or sig.size <= 0:
            raise ValueError("lane entries require position_key, event_ticker and a size")
        if self.has_sharp_lane_entry(sig.event_ticker):
            return False
        self.conn.execute(
            "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,side,"
            "position_key,would_trade,reason,fair,price,size,commence_time,net_edge,tags,"
            "mid,model_side,devig_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(sig.created_at).isoformat(),
                SHARP_LANE_RULES,
                decision_window(sig.created_at, sig.commence_time),
                SHARP_LANE_STRATEGY,
                sig.ticker,
                sig.side.value,
                sig.position_key,
                1,
                SHARP_LANE_REASON,
                str(sig.fair_prob),
                str(sig.limit_price),
                str(sig.size),
                self._utc(sig.commence_time).isoformat() if sig.commence_time else None,
                str(sig.fair_prob - sig.limit_price - fee / sig.size),
                ",".join(sorted(sig.tags)) if sig.tags else None,
                *self._model_side_values(sig),
                sig.devig_json,
            ),
        )
        self.conn.commit()
        return True

    def _sharp_lane_pnl(self, ticker: str, result: str) -> Decimal:
        """Settlement PnL of the sharp lane's own fills in `ticker`."""
        rows = self.conn.execute(
            f"SELECT side,price,count,fee FROM fills WHERE ticker=? AND {sharp_lane_sql()}",
            (ticker,),
        ).fetchall()
        pnl = Decimal(0)
        for side, price, count, fee in rows:
            contracts = Decimal(count)
            pnl -= Decimal(price) * contracts + Decimal(fee)
            if side == result:
                pnl += contracts
        return pnl

    # ---- underdog lane ------------------------------------------------------

    @staticmethod
    def underdog_lane_key(event_ticker: str, outcome: str) -> str:
        return f"{UNDERDOG_LANE_KEY_PREFIX}{event_ticker}:{outcome}"

    def open_underdog_lane_orders(self) -> list[PaperOrder]:
        return [o for o in self.open_paper_orders() if UNDERDOG_LANE_TAG in (o.tags or ())]

    def underdog_lane_event_state(self, event_ticker: str) -> str | None:
        """`held` once the lane has filled in this game (settled or not), `resting` while
        one of its orders is open there, else None: the lane takes one side per game."""
        held = self.conn.execute(
            f"SELECT 1 FROM fills WHERE event_ticker=? AND {lane_fill_sql()} LIMIT 1",
            (event_ticker,),
        ).fetchone()
        if held is not None or self.underdog_lane_nocash_held(event_ticker):
            return "held"
        resting = self.conn.execute(
            "SELECT 1 FROM paper_orders WHERE status='open' AND event_ticker=? "
            f"AND {lane_fill_sql()} LIMIT 1",
            (event_ticker,),
        ).fetchone()
        return None if resting is None else "resting"

    def underdog_lane_open_cost(self) -> Decimal:
        """Cash tied up by the lane: unsettled lane fills plus its resting orders."""
        fills = self.conn.execute(
            "SELECT f.price,f.count,f.fee FROM fills f LEFT JOIN settlements s "
            f"ON s.ticker=f.ticker WHERE s.ticker IS NULL AND {lane_fill_sql('f')}"
        ).fetchall()
        total = sum(
            (Decimal(price) * Decimal(count) + Decimal(fee) for price, count, fee in fills),
            Decimal(0),
        )
        return total + sum(
            (
                o.price * o.size + o.maker_fee
                for o in self.open_underdog_lane_orders()
                if NO_CASH_TAG not in (o.tags or ())
            ),
            Decimal(0),
        )

    def has_underdog_lane_entry(self, event_ticker: str) -> bool:
        """Whether the instant-fill book already holds a pick in this game."""
        prefix = self.underdog_lane_key(event_ticker, "")
        row = self.conn.execute(
            "SELECT 1 FROM shadow_decisions WHERE reason=? AND substr(position_key,1,?)=? LIMIT 1",
            (UNDERDOG_LANE_REASON, len(prefix), prefix),
        ).fetchone()
        return row is not None

    def record_underdog_lane_entry(self, sig: Signal, fee: Decimal) -> bool:
        """Log `sig` in the instant-fill book: the pick as if it had filled at its price
        the moment it was made. One per game; never touches cash.

        `net_edge` is fair - price - fee per contract, so the whole-order fee can be
        read back as (fair - price - net_edge) * size.
        """
        if sig.position_key is None or sig.event_ticker is None or sig.size <= 0:
            raise ValueError("lane entries require position_key, event_ticker and a size")
        if self.has_underdog_lane_entry(sig.event_ticker):
            return False
        created_at = self._utc(sig.created_at)
        self.conn.execute(
            "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,side,"
            "position_key,would_trade,reason,fair,price,size,commence_time,net_edge,tags,"
            "mid,model_side,devig_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                created_at.isoformat(),
                UNDERDOG_LANE_RULES,
                decision_window(sig.created_at, sig.commence_time),
                sig.strategy,
                sig.ticker,
                sig.side.value,
                sig.position_key,
                1,
                UNDERDOG_LANE_REASON,
                str(sig.fair_prob),
                str(sig.limit_price),
                str(sig.size),
                self._utc(sig.commence_time).isoformat() if sig.commence_time else None,
                str(sig.fair_prob - sig.limit_price - fee / sig.size),
                ",".join(sorted(sig.tags)) if sig.tags else None,
                *self._model_side_values(sig),
                sig.devig_json,
            ),
        )
        self.conn.commit()
        return True

    def _underdog_lane_pnl(self, ticker: str, result: str) -> Decimal:
        """Settlement PnL of the lane's own fills in `ticker`."""
        rows = self.conn.execute(
            f"SELECT side,price,count,fee FROM fills WHERE ticker=? AND {lane_fill_sql()}",
            (ticker,),
        ).fetchall()
        pnl = Decimal(0)
        for side, price, count, fee in rows:
            contracts = Decimal(count)
            pnl -= Decimal(price) * contracts + Decimal(fee)
            if side == result:
                pnl += contracts
        return pnl

    def maker_shadow_metrics(self) -> dict[str, Decimal | int | None]:
        filled = int(
            self.conn.execute("SELECT COUNT(*) FROM maker_shadow WHERE status='filled'").fetchone()[
                0
            ]
        )
        rows = self.conn.execute(
            "SELECT m.ticker, m.side, m.price, m.size, m.maker_fee, m.expires_at, s.result,"
            " m.expiry_quote_at, m.expiry_yes_bid, m.expiry_yes_ask"
            " FROM maker_shadow m LEFT JOIN settlements s ON s.ticker=m.ticker"
            " WHERE m.status='filled'"
        )
        pnl = Decimal(0)
        settled = 0
        clvs: list[Decimal] = []
        for ticker, side, price, size, fee, expires_at, result, frozen_at, f_bid, f_ask in rows:
            if result is not None:
                settled += 1
                cost = Decimal(price) * Decimal(size) + Decimal(fee)
                cost = Decimal(size) - cost if result == side else -cost
                pnl += cost
            # Copied by the archive before it removed the ticker's quote_snapshots rows.
            quote: tuple[str, str] | None
            if frozen_at is not None:
                quote = None if f_bid is None or f_ask is None else (str(f_bid), str(f_ask))
            else:
                quote = self.quote_at(str(ticker), str(expires_at))
            if quote is not None:
                mid = (Decimal(quote[0]) + Decimal(quote[1])) / 2
                side_mid = mid if side == OutcomeSide.yes.value else Decimal(1) - mid
                clvs.append(side_mid - Decimal(price))
        return {
            "filled": filled,
            "settled": settled,
            "pnl": pnl,
            "clv_count": len(clvs),
            "mean_clv": sum(clvs, Decimal(0)) / len(clvs) if clvs else None,
            **self._maker_rule_metrics("fill_trade_through_at", "trade_through"),
            **self._maker_rule_metrics("fill_optimistic_at", "optimistic"),
            **self._maker_rule_metrics("fill_queue_at", "queue"),
        }

    def _maker_rule_metrics(self, fill_column: str, prefix: str) -> dict[str, Decimal | int | None]:
        rows = self.conn.execute(
            f"SELECT m.ticker,m.side,m.price,m.size,m.maker_fee,m.{fill_column},m.clv_kalshi,"
            "m.clv_exit,s.result FROM maker_shadow m LEFT JOIN settlements s ON s.ticker=m.ticker "
            "WHERE m.score_status='scored'"
        ).fetchall()
        total = len(rows)
        filled_rows = [row for row in rows if row[5] is not None]
        settled = 0
        pnl = Decimal(0)
        clvs: list[Decimal] = []
        exit_clvs: list[Decimal] = []
        for _ticker, side, price, size, fee, _fill_at, clv, clv_exit, result in filled_rows:
            if result is not None:
                settled += 1
                payout = Decimal(size) if result == side else Decimal(0)
                pnl += payout - Decimal(price) * Decimal(size) - Decimal(fee)
            if clv is not None:
                clvs.append(Decimal(clv))
            if clv_exit is not None:
                exit_clvs.append(Decimal(clv_exit))
        return {
            f"{prefix}_scored": total,
            f"{prefix}_filled": len(filled_rows),
            f"{prefix}_fill_rate": Decimal(len(filled_rows)) / Decimal(total) if total else None,
            f"{prefix}_settled": settled,
            f"{prefix}_pnl": pnl,
            f"{prefix}_clv_count": len(clvs),
            f"{prefix}_mean_clv": sum(clvs, Decimal(0)) / len(clvs) if clvs else None,
            f"{prefix}_exit_clv_count": len(exit_clvs),
            f"{prefix}_mean_exit_clv": (
                sum(exit_clvs, Decimal(0)) / len(exit_clvs) if exit_clvs else None
            ),
        }

    # ---- cash ---------------------------------------------------------------

    @property
    def cash(self) -> Decimal:
        row = self.conn.execute("SELECT balance FROM cash WHERE id = 1").fetchone()
        return Decimal(row[0])

    def _set_cash(self, value: Decimal) -> None:
        self.conn.execute("UPDATE cash SET balance = ? WHERE id = 1", (str(value),))

    # ---- signals / fills ----------------------------------------------------

    def remember_markets(self, markets: Sequence[Market]) -> None:
        """Keep the human-readable title of every market we signalled on."""
        self.conn.executemany(
            "INSERT OR REPLACE INTO markets (ticker, title, subtitle) VALUES (?,?,?)",
            [(m.ticker, m.title, m.subtitle) for m in markets if m.title],
        )
        self.conn.commit()

    def remember_event_titles(self, rows: Sequence[tuple[str, str, str | None]]) -> None:
        stamp = self._utc(datetime.now(timezone.utc)).isoformat()
        self.conn.executemany(
            "INSERT OR REPLACE INTO event_titles "
            "(event_ticker,title,sub_title,fetched_at) VALUES (?,?,?,?)",
            [(event_ticker, title, sub_title, stamp) for event_ticker, title, sub_title in rows],
        )
        if rows:
            self.conn.commit()

    def event_titles(self) -> dict[str, tuple[str, str | None]]:
        rows = self.conn.execute("SELECT event_ticker,title,sub_title FROM event_titles")
        return {
            str(event_ticker): (str(title), None if sub_title is None else str(sub_title))
            for event_ticker, title, sub_title in rows
        }

    def game_label(
        self, event_ticker: str, titles: Mapping[str, tuple[str, str | None]] | None = None
    ) -> str:
        """Plain-English game, e.g. 'USC vs Indiana (Nov 14)'; the ticker if unknown."""
        known = (titles if titles is not None else self.event_titles()).get(event_ticker)
        if not known or not known[0]:
            return event_ticker
        when = re.search(r"\(([^()]*)\)\s*$", known[1] or "")
        return f"{known[0]} ({when.group(1)})" if when else known[0]

    def position_label(
        self,
        ticker: str,
        side: OutcomeSide,
        titles: Mapping[str, tuple[str, str | None]] | None = None,
    ) -> tuple[str, str]:
        """(bet, game) in plain English for an open position, e.g.
        ('Indiana wins', 'USC vs Indiana (Nov 14)') for YES on the Indiana market, or
        ('Fresno St. does NOT win', 'Fresno St. vs Texas St. (Nov 14)') for NO."""
        row = self.conn.execute("SELECT title FROM markets WHERE ticker=?", (ticker,)).fetchone()
        title = str(row[0]).strip() if row is not None and row[0] else ""
        game = self.game_label(ticker.rsplit("-", 1)[0], titles)
        if not title:
            return f"{side.value.upper()} on {ticker}", game
        if side == OutcomeSide.yes:
            return title, game
        if title.endswith(" wins"):
            return f"{title[: -len(' wins')]} does NOT win", game
        return f"NOT: {title}", game

    def missing_event_titles(self, event_tickers: Iterable[str]) -> list[str]:
        known = self.event_titles()
        return list(
            dict.fromkeys(ticker for ticker in event_tickers if ticker and ticker not in known)
        )

    def record_signal(self, sig: Signal, acted: bool) -> int:
        cur = self.conn.execute(
            "INSERT INTO signals (created_at, strategy, ticker, side, fair_prob, limit_price,"
            " edge, size, rationale, acted, rules_version, position_key, event_ticker, tags,"
            " commence_time, devig_json, reference_source, book_count, book_spread,"
            " book_probs_json,"
            " fair_pre_haircut, fee_type, fee_multiplier)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(sig.created_at).isoformat(),
                sig.strategy,
                sig.ticker,
                sig.side.value,
                str(sig.fair_prob),
                str(sig.limit_price),
                str(sig.edge),
                str(sig.size),
                sig.rationale,
                int(acted),
                sig.rules_version,
                sig.position_key,
                sig.event_ticker,
                ",".join(sorted(sig.tags)) if sig.tags is not None else None,
                self._utc(sig.commence_time).isoformat() if sig.commence_time else None,
                sig.devig_json,
                sig.reference_source,
                sig.book_count,
                str(sig.book_spread) if sig.book_spread is not None else None,
                sig.book_probs_json,
                str(sig.fair_pre_haircut) if sig.fair_pre_haircut is not None else None,
                sig.fee_type,
                str(sig.fee_multiplier) if sig.fee_multiplier is not None else None,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def record_fill(
        self,
        strategy: str,
        ticker: str,
        side: OutcomeSide,
        price: Decimal,
        count: Decimal,
        fee: Decimal,
        fair_prob: Decimal,
        at: datetime | None = None,
        *,
        rules_version: str | None = None,
        position_key: str | None = None,
        event_ticker: str | None = None,
        tags: tuple[str, ...] | None = None,
        commence_time: datetime | None = None,
        fee_model_version: str | None = None,
        net_edge: Decimal | None = None,
    ) -> None:
        cost = price * count + fee
        if cost > self.cash:
            raise ValueError(f"insufficient paper cash: need {cost}, have {self.cash}")
        self.conn.execute(
            "INSERT INTO fills (created_at, strategy, ticker, side, price, count, fee, fair_prob,"
            " net_edge, rules_version, position_key, event_ticker, tags, commence_time,"
            " fee_model_version, fee_paid) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(at or datetime.now(timezone.utc)).isoformat(),
                strategy,
                ticker,
                side.value,
                str(price),
                str(count),
                str(fee),
                str(fair_prob),
                str(net_edge) if net_edge is not None else None,
                rules_version,
                position_key,
                event_ticker,
                ",".join(sorted(tags)) if tags is not None else None,
                self._utc(commence_time).isoformat() if commence_time else None,
                fee_model_version,
                str(fee),
            ),
        )
        self._set_cash(self.cash - cost)
        self.conn.commit()

    @staticmethod
    def _fill_filter(strategy: str | None, league: str | None) -> tuple[str, tuple[str, ...]]:
        """SQL suffix restricting fills `f` to one strategy and/or one Kalshi series."""
        where = ""
        args: tuple[str, ...] = ()
        if strategy is not None:
            where, args = where + " AND f.strategy = ?", (*args, strategy)
        if league is not None:
            esc = league.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where, args = where + " AND f.ticker LIKE ? ESCAPE '\\'", (*args, esc + "-%")
        return where, args

    def positions(self, strategy: str | None = None, league: str | None = None) -> list[Position]:
        where, args = self._fill_filter(strategy, league)
        rows = self.conn.execute(
            "SELECT f.ticker, f.side, f.price, f.count, f.fee, f.fair_prob FROM fills f"
            " LEFT JOIN settlements s ON s.ticker = f.ticker WHERE s.ticker IS NULL" + where,
            args,
        ).fetchall()
        agg: dict[tuple[str, OutcomeSide], list[Decimal]] = {}
        for ticker, side, price, count, fee, fair in rows:
            key = (ticker, OutcomeSide(side))
            cnt, cost, fair_w = agg.setdefault(key, [Decimal(0), Decimal(0), Decimal(0)])
            c, p, f, fp = Decimal(count), Decimal(price), Decimal(fee), Decimal(fair)
            agg[key] = [cnt + c, cost + p * c + f, fair_w + fp * c]
        return [
            Position(t, s, cnt, cost, (fair_w / cnt) if cnt else Decimal(0))
            for (t, s), (cnt, cost, fair_w) in sorted(agg.items())
        ]

    def position_count(
        self, ticker: str, side: OutcomeSide, strategy: str | None = None
    ) -> Decimal:
        """Open contracts on a side; per strategy when given so paper books stay independent."""
        return sum(
            (p.count for p in self.positions(strategy) if p.ticker == ticker and p.side == side),
            Decimal(0),
        )

    def open_tickers(self) -> list[str]:
        return sorted({p.ticker for p in self.positions()})

    def unsettled_tickers(self) -> list[str]:
        """Tickers with fills, signals, or filled shadows not yet seen to resolve."""
        rows = self.conn.execute(
            "SELECT DISTINCT t FROM (SELECT ticker AS t FROM fills UNION"
            " SELECT ticker FROM signals UNION SELECT ticker FROM maker_shadow"
            " WHERE status='filled') WHERE t NOT IN (SELECT ticker FROM settlements)"
            " ORDER BY t"
        ).fetchall()
        return [r[0] for r in rows]

    def unsettled_event_tickers(self) -> list[str]:
        event_tickers: list[str] = []
        for ticker in self.unsettled_tickers():
            row = self.conn.execute(
                "SELECT event_ticker FROM fills WHERE ticker=? AND event_ticker IS NOT NULL"
                " AND event_ticker != '' ORDER BY id DESC LIMIT 1",
                (ticker,),
            ).fetchone()
            event_tickers.append(str(row[0]) if row else ticker.rsplit("-", 1)[0])
        return list(dict.fromkeys(event_tickers))

    def untitled_tickers(self) -> list[str]:
        """Tickers with a fill or signal but no remembered market title yet."""
        rows = self.conn.execute(
            "SELECT DISTINCT t FROM (SELECT ticker AS t FROM fills UNION"
            " SELECT ticker FROM signals) WHERE t NOT IN"
            " (SELECT ticker FROM markets WHERE title != '') ORDER BY t"
        ).fetchall()
        return [r[0] for r in rows]

    # ---- settlement ---------------------------------------------------------

    def settle(self, ticker: str, result: OutcomeSide, at: datetime | None = None) -> Decimal:
        """Settle every open fill in `ticker`: winning contracts pay $1 each."""
        if self.conn.execute("SELECT 1 FROM settlements WHERE ticker = ?", (ticker,)).fetchone():
            return Decimal(0)
        rows = self.conn.execute(
            "SELECT side, price, count, fee FROM fills WHERE ticker = ?", (ticker,)
        ).fetchall()
        payout = Decimal(0)
        cost = Decimal(0)
        for side, price, count, fee in rows:
            c = Decimal(count)
            cost += Decimal(price) * c + Decimal(fee)
            if OutcomeSide(side) == result:
                payout += c
        pnl = payout - cost
        self.conn.execute(
            "INSERT INTO settlements (ticker, settled_at, result, pnl) VALUES (?,?,?,?)",
            (
                ticker,
                self._utc(at or datetime.now(timezone.utc)).isoformat(),
                result.value,
                str(pnl),
            ),
        )
        self._set_cash(self.cash + payout)
        self.conn.execute(
            "UPDATE paper_orders SET status='cancelled',status_at=?,cancel_reason=? "
            "WHERE ticker=? AND status='open'",
            (self._utc(at or datetime.now(timezone.utc)).isoformat(), "market_settled", ticker),
        )
        self.conn.commit()
        try:
            self.tag_injuries([ticker])
        except Exception:
            log.exception("injury tagging failed for %s", ticker)
        return pnl

    # ---- injury snapshots / fill tagging ------------------------------------

    def record_injury_snapshots(
        self,
        rows: Sequence[InjurySnapshotRow],
        run_id: int | None = None,
        at: datetime | None = None,
    ) -> int:
        """Record the current ESPN injury rows for the relevant teams, change-only.

        ESPN returns the whole current list on every fetch, and almost every entry is
        unchanged from the last one. An entry equal to the athlete's latest stored row
        (position, status, status_type, reported_at, detail) moves that row's
        last_seen_at instead of adding a row. Readers match on reported_at and status,
        never on fetched_at, so they see the same rows' values either way."""
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        for row in rows:
            values = (
                row.position,
                row.status,
                row.status_type,
                self._utc(row.reported_at).isoformat() if row.reported_at else None,
                row.detail,
            )
            latest = self.conn.execute(
                "SELECT id,COALESCE(last_seen_at,fetched_at),position,status,status_type,"
                "reported_at,detail FROM injury_snapshots WHERE sport=? AND team_id=? "
                "AND athlete=? ORDER BY fetched_at DESC,id DESC LIMIT 1",
                (row.sport, row.team_id, row.athlete),
            ).fetchone()
            if latest is not None and tuple(latest[2:]) == values and stamp >= str(latest[1]):
                self.conn.execute(
                    "UPDATE injury_snapshots SET last_seen_at=? WHERE id=?", (stamp, latest[0])
                )
                continue
            self.conn.execute(
                "INSERT INTO injury_snapshots (fetched_at, sport, team_id, athlete, position,"
                " status, status_type, reported_at, detail, run_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (stamp, row.sport, row.team_id, row.athlete, *values, run_id),
            )
        self.conn.commit()
        return len(rows)

    def injury_snapshot_events(self, now: datetime) -> list[str]:
        """Event tickers whose teams need an injury snapshot this run: every
        event with an open position, settled in the last day (so a game that
        settles mid-run still gets covered), or signalled in the last 7 days."""
        cutoff_signal = self._utc(now - timedelta(days=7)).isoformat()
        cutoff_settle = self._utc(now - timedelta(days=1)).isoformat()
        rows = self.conn.execute(
            "SELECT DISTINCT f.event_ticker FROM fills f"
            " LEFT JOIN settlements s ON s.ticker = f.ticker"
            " WHERE f.event_ticker IS NOT NULL AND f.event_ticker != ''"
            " AND (s.ticker IS NULL OR s.settled_at >= ?)"
            " UNION SELECT DISTINCT event_ticker FROM signals"
            " WHERE event_ticker IS NOT NULL AND event_ticker != '' AND created_at >= ?",
            (cutoff_settle, cutoff_signal),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def event_teams(self, event_ticker: str) -> tuple[str | None, set[str]]:
        """(sport, team ids) for an event. Resolved from leg codes on the
        event's fills/signals plus the two team codes glued into the event
        ticker suffix (e.g. KXNFLGAME-25OCT26DETKC -> DET + KC), which covers
        legs we never signalled."""
        from prediction_bot.odds import KALSHI_SERIES_TO_SPORT
        from prediction_bot.teams import team_for_code

        series = event_ticker.split("-", 1)[0]
        sport = KALSHI_SERIES_TO_SPORT.get(series)
        if sport is None:
            return None, set()
        team_ids: set[str] = set()
        rows = self.conn.execute(
            "SELECT DISTINCT ticker FROM fills WHERE event_ticker=?"
            " UNION SELECT DISTINCT ticker FROM signals WHERE event_ticker=?",
            (event_ticker, event_ticker),
        ).fetchall()
        for row in rows:
            ticker = str(row[0])
            if ticker.startswith(event_ticker + "-"):
                team = team_for_code(series, ticker[len(event_ticker) + 1 :])
                if team is not None:
                    team_ids.add(team)
        if len(team_ids) < 2:
            suffix = event_ticker.split("-", 1)[1]
            match = re.match(r"^\d{2}[A-Z]{3}\d{2}(.*)$", suffix)
            glued = match.group(1) if match else ""
            if glued:
                splits = [
                    (a, b)
                    for i in range(1, len(glued))
                    if (a := team_for_code(series, glued[:i])) is not None
                    and (b := team_for_code(series, glued[i:])) is not None
                ]
                if len(set(splits)) == 1:
                    team_ids.update(splits[0])
        return sport, team_ids

    def tag_injuries(self, tickers: Sequence[str] | None = None) -> int:
        """(Re)compute the injury tag on every fill for `tickers` (all fills
        when None). Idempotent: called at settlement and by the backfill."""
        from prediction_bot.injuries import flag_for_fill
        from prediction_bot.teams import team_for_code

        where = ""
        if tickers is not None:
            # An explicit empty selection means nothing to tag — not "all".
            if not tickers:
                return 0
            where = f"WHERE ticker IN ({','.join('?' for _ in tickers)})"
        rows = self.conn.execute(
            "SELECT id, created_at, ticker, side, position_key, event_ticker, commence_time"
            f" FROM fills {where}",
            tuple(tickers or ()),
        ).fetchall()
        tagged = 0
        for fill_id, created, ticker, side, position_key, event_ticker, commence in rows:
            sport, teams = self.event_teams(str(event_ticker)) if event_ticker else (None, set())
            series = str(ticker).split("-", 1)[0]
            leg_team = (
                team_for_code(series, str(ticker)[len(str(event_ticker)) + 1 :])
                if event_ticker and str(ticker).startswith(str(event_ticker) + "-")
                else None
            )
            own_team: str | None = None
            opponent: str | None = None
            if leg_team is not None:
                others = teams - {leg_team}
                if OutcomeSide(side) == OutcomeSide.yes:
                    own_team = leg_team
                    opponent = next(iter(others), None)
                else:
                    # Buying "<leg> NO" in a 2-team event is a position on the
                    # other team winning.
                    opponent = leg_team
                    own_team = next(iter(others), None)
            elif position_key and ":" in str(position_key):
                outcome = str(position_key).rsplit(":", 1)[1]
                if outcome.startswith("not:"):
                    opponent = outcome[4:]
                    own_team = next(iter(teams - {opponent}), None)
                else:
                    own_team = outcome
                    opponent = next(iter(teams - {own_team}), None)
            created_dt = datetime.fromisoformat(str(created))
            commence_dt = datetime.fromisoformat(str(commence)) if commence else None
            flag, detail, source = flag_for_fill(
                self.conn,
                sport=sport,
                own_team=own_team,
                opponent=opponent,
                created_at=created_dt,
                commence_time=commence_dt,
            )
            self.conn.execute(
                "UPDATE fills SET injury_flag=?, injury_detail=?, injury_source=? WHERE id=?",
                (flag, detail, source, fill_id),
            )
            tagged += 1
        self.conn.commit()
        return tagged

    # ---- reporting ----------------------------------------------------------

    def predictions(self, limit: int = 0) -> list[Prediction]:
        """Every recorded signal (newest first) with the market's result once settled."""
        sql = (
            "SELECT g.created_at, g.strategy, g.ticker, g.side, g.limit_price, g.fair_prob,"
            " g.edge, g.size, g.rationale, g.acted, s.result, m.title,"
            " EXISTS (SELECT 1 FROM fills f WHERE f.ticker = g.ticker AND f.side = g.side"
            " AND f.strategy = g.strategy AND f.created_at >= g.created_at) FROM signals g"
            " LEFT JOIN settlements s ON s.ticker = g.ticker"
            " LEFT JOIN markets m ON m.ticker = g.ticker ORDER BY g.id DESC"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [
            Prediction(
                created_at=r[0],
                strategy=r[1],
                ticker=r[2],
                side=OutcomeSide(r[3]),
                limit_price=Decimal(r[4]),
                fair_prob=Decimal(r[5]),
                edge=Decimal(r[6]),
                size=Decimal(r[7]),
                rationale=r[8],
                acted=bool(r[9]),
                result=OutcomeSide(r[10]) if r[10] else None,
                title=r[11] or "",
                filled=bool(r[12]),
            )
            for r in self.conn.execute(sql)
        ]

    def trades(self) -> list[Trade]:
        """Every paper fill (newest first) with the settlement result once known."""
        event_titles = self.event_titles()
        rows = self.conn.execute(
            "SELECT f.created_at, f.strategy, f.ticker, f.side, f.price, f.count, f.fee,"
            " f.fair_prob, s.result, s.settled_at, m.title,"
            " COALESCE(f.commence_time, f.commence_time_backfill), f.rules_version,"
            " f.event_ticker FROM fills f"
            " LEFT JOIN settlements s ON s.ticker = f.ticker"
            " LEFT JOIN markets m ON m.ticker = f.ticker ORDER BY f.id DESC"
        )
        return [
            Trade(
                created_at=r[0],
                strategy=r[1],
                ticker=r[2],
                side=OutcomeSide(r[3]),
                price=Decimal(r[4]),
                count=Decimal(r[5]),
                fee=Decimal(r[6]),
                fair_prob=Decimal(r[7]),
                result=OutcomeSide(r[8]) if r[8] else None,
                settled_at=r[9],
                title=r[10] or "",
                commence=r[11],
                event_title=event_titles.get(str(r[13] or r[2].rsplit("-", 1)[0]), ("", None))[0]
                or None,
                rules_version=None if r[12] is None else str(r[12]),
            )
            for r in rows
        ]

    def record_consensus(
        self,
        seen: dict[str, dict[str, ConsensusOdds]],
        at: datetime | None = None,
        event_links: Mapping[str, str] | None = None,
    ) -> int:
        """Persist one row per (feed, event, team) of sportsbook consensus seen this cycle.

        `seen` maps feed name -> event_id -> ConsensusOdds, already deduplicated by the
        caller across co-running strategies sharing one odds client. These snapshots are
        the raw material for per-league calibration and line-movement signals.

        `event_links` maps Odds API event ids to the Kalshi event ticker a strategy matched
        them to. Each row also keeps every book's raw decimal odds and `last_update`
        (`book_odds_json`), so a single book's fair price (e.g. the Pinnacle close) can be
        recomputed later.
        """
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        links = event_links or {}
        rows = []
        for feed, events in seen.items():
            for game in events.values():
                book_odds = json.dumps(
                    {
                        book: {
                            "odds": {name: str(price) for name, price in odds.items()},
                            "last_update": game.book_updates.get(book),
                        }
                        for book, odds in sorted(game.book_odds.items())
                    },
                    separators=(",", ":"),
                )
                for team, prob in game.probs.items():
                    rows.append(
                        (
                            stamp,
                            feed,
                            game.event_id,
                            game.home_team,
                            game.away_team,
                            game.commence_time,
                            team,
                            str(prob),
                            game.books_used,
                            self._max_book_update(game.book_updates),
                            book_odds,
                            links.get(game.event_id),
                        )
                    )
        self.conn.executemany(
            "INSERT INTO odds_snapshots (created_at, feed, event_id, home_team, away_team,"
            " commence_time, team, prob, books_used, max_book_update, book_odds_json,"
            " event_ticker) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        from prediction_bot import kickoffs

        for feed_events in seen.values():
            for game in feed_events.values():
                linked = links.get(game.event_id)
                if linked:
                    kickoffs.observe(
                        self.conn, linked, game.commence_time, "odds", stamp, game.event_id
                    )
        self.conn.commit()
        return len(rows)

    def record_feed_stats(
        self,
        stats: Mapping[str, FeedStat],
        eligibility: Mapping[str, bool],
        at: datetime | None = None,
    ) -> int:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        rows = [
            (
                stamp,
                feed,
                stat.lead_p50_h,
                stat.lead_p90_h,
                stat.pulls_14d,
                stat.useful_pulls_14d,
                int(stat.provisional),
                int(eligibility[feed]),
            )
            for feed, stat in stats.items()
        ]
        self.conn.executemany(
            "INSERT INTO feed_stats (computed_at,feed,lead_p50_h,lead_p90_h,pulls_14d,"
            "useful_pulls_14d,provisional,eligible) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        if rows:
            self.conn.commit()
        return len(rows)

    def record_feed_pulls(
        self,
        pulls: Mapping[str, int],
        rules_version: str,
        at: datetime | None = None,
        requests_last: Mapping[str, int | None] | None = None,
    ) -> int:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        rows = [
            (
                stamp,
                feed,
                rules_version,
                candidates,
                None if requests_last is None else requests_last.get(feed),
            )
            for feed, candidates in sorted(pulls.items())
        ]
        self.conn.executemany(
            "INSERT INTO feed_pulls "
            "(created_at,feed,rules_version,candidates,requests_last) VALUES (?,?,?,?,?)",
            rows,
        )
        if rows:
            self.conn.commit()
        return len(rows)

    def record_shadow_only_pulls(
        self,
        credits: Mapping[str, int],
        since: datetime,
        rules_version: str,
        at: datetime | None = None,
    ) -> int:
        """A `feed_pulls` row (candidates 0, shadow_only) for every feed that spent
        credits this cycle without a row since `since`, so no credit goes unrecorded.
        Only primary strategies write `feed_pulls`; a shadow strategy's fetch did not."""
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        start = self._utc(since).isoformat()
        rows = [
            (stamp, feed, rules_version, int(spent))
            for feed, spent in sorted(credits.items())
            if spent > 0
            and self.conn.execute(
                "SELECT 1 FROM feed_pulls WHERE feed=? AND created_at>=?", (feed, start)
            ).fetchone()
            is None
        ]
        self.conn.executemany(
            "INSERT INTO feed_pulls (created_at,feed,rules_version,candidates,requests_last,"
            "shadow_only) VALUES (?,?,?,0,?,1)",
            rows,
        )
        if rows:
            self.conn.commit()
        return len(rows)

    def record_feed_pull_gate_candidates(
        self,
        candidates: Mapping[str, int],
        since: datetime,
    ) -> int:
        cutoff = self._utc(since).isoformat()
        rows = self.conn.execute(
            "SELECT id,feed FROM feed_pulls WHERE created_at>=?",
            (cutoff,),
        ).fetchall()
        self.conn.executemany(
            "UPDATE feed_pulls SET gate_candidates=? WHERE id=?",
            [(int(candidates.get(str(feed), 0)), int(row_id)) for row_id, feed in rows],
        )
        if rows:
            self.conn.commit()
        return len(rows)

    def record_measure_pull(
        self, feed: str, event_ticker: str, target: str, kickoff: datetime, at: datetime
    ) -> None:
        self.conn.execute(
            "INSERT INTO measure_pulls (created_at,feed,event_ticker,target,kickoff) "
            "VALUES (?,?,?,?,?)",
            (self._utc(at).isoformat(), feed, event_ticker, target, self._utc(kickoff).isoformat()),
        )
        self.conn.commit()

    def measure_pulls_on(self, day: date) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM measure_pulls WHERE substr(created_at,1,10)=?",
            (day.isoformat(),),
        ).fetchone()
        return int(row[0])

    def record_feed_skips(
        self,
        skips: Mapping[str, str],
        at: datetime | None = None,
    ) -> int:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        rows = [(stamp, feed, reason) for feed, reason in sorted(skips.items())]
        self.conn.executemany(
            "INSERT INTO feed_skips (created_at,feed,reason) VALUES (?,?,?)",
            rows,
        )
        if rows:
            self.conn.commit()
        return len(rows)

    def odds_pacer_carry(self) -> float:
        row = self.conn.execute("SELECT carry FROM odds_pacer_state WHERE id=1").fetchone()
        return float(row[0]) if row is not None else 0.0

    def record_odds_pacer_carry(self, carry: float, at: datetime | None = None) -> None:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        self.conn.execute(
            "INSERT INTO odds_pacer_state(id,carry,updated_at) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET carry=excluded.carry,updated_at=excluded.updated_at",
            (max(-1.0, min(float(carry), 1.0)), stamp),
        )
        self.conn.commit()

    def cadence_day(self, day: date) -> dict[str, object] | None:
        row = self.conn.execute(
            "SELECT day,static_w,dyn_count,dyn_json,blended_w,budget,pulled,feeds_json,mode"
            " FROM cadence_days WHERE day=?",
            (day.isoformat(),),
        ).fetchone()
        if row is None:
            return None
        return {
            "day": row[0],
            "static_w": row[1],
            "dyn_count": row[2],
            "dyn_json": row[3],
            "blended_w": row[4],
            "budget": row[5],
            "pulled": row[6],
            "feeds_json": row[7],
            "mode": row[8],
        }

    def record_cadence_day(
        self,
        day: date,
        *,
        static_w: float,
        dyn_count: int | None,
        dyn_json: str | None,
        blended_w: float,
        budget: float,
        mode: str,
        at: datetime | None = None,
    ) -> None:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        self.conn.execute(
            "INSERT INTO cadence_days"
            " (day,static_w,dyn_count,dyn_json,blended_w,budget,pulled,feeds_json,mode,updated_at)"
            " VALUES(?,?,?,?,?,?,0,NULL,?,?)"
            " ON CONFLICT(day) DO UPDATE SET static_w=excluded.static_w,"
            " dyn_count=COALESCE(excluded.dyn_count, cadence_days.dyn_count),"
            " dyn_json=COALESCE(excluded.dyn_json, cadence_days.dyn_json),"
            " blended_w=excluded.blended_w,budget=excluded.budget,mode=excluded.mode,"
            " updated_at=excluded.updated_at",
            (day.isoformat(), static_w, dyn_count, dyn_json, blended_w, budget, mode, stamp),
        )
        self.conn.commit()

    def cadence_granted(self, day: date) -> float:
        row = self.conn.execute(
            "SELECT granted FROM cadence_days WHERE day=?", (day.isoformat(),)
        ).fetchone()
        return 0.0 if row is None or row[0] is None else float(row[0])

    def add_cadence_granted(self, day: date, amount: float, at: datetime | None = None) -> None:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        self.conn.execute(
            "UPDATE cadence_days SET granted=COALESCE(granted,0)+?,updated_at=? WHERE day=?",
            (float(amount), stamp, day.isoformat()),
        )
        self.conn.commit()

    def record_cadence_pulls(
        self,
        day: date,
        pulled: int,
        feeds_json: str,
        at: datetime | None = None,
        mode: str | None = None,
    ) -> None:
        stamp = self._utc(at or datetime.now(timezone.utc)).isoformat()
        row = self.conn.execute(
            "SELECT feeds_json FROM cadence_days WHERE day=?", (day.isoformat(),)
        ).fetchone()
        feeds: list[str] = []
        if row is not None and row[0]:
            with contextlib.suppress(ValueError, TypeError):
                feeds = list(json.loads(row[0]))
        with contextlib.suppress(ValueError, TypeError):
            feeds += list(json.loads(feeds_json))
        merged = json.dumps(sorted(set(feeds)))
        self.conn.execute(
            "INSERT INTO cadence_days (day,pulled,feeds_json,mode,updated_at)"
            " VALUES(?,?,?,?,?)"
            " ON CONFLICT(day) DO UPDATE SET pulled=cadence_days.pulled+excluded.pulled,"
            " feeds_json=excluded.feeds_json,"
            " mode=COALESCE(cadence_days.mode, excluded.mode),"
            " updated_at=excluded.updated_at",
            (day.isoformat(), pulled, merged, mode, stamp),
        )
        self.conn.commit()

    @staticmethod
    def _odds_trigger_ask(ask: Decimal | str) -> str:
        return format(Decimal(str(ask)).normalize(), "f")

    def has_odds_trigger(
        self,
        feed: str,
        ticker: str,
        ask: Decimal | str,
        since: datetime | None = None,
    ) -> bool:
        if since is not None:
            return (
                self.conn.execute(
                    "SELECT 1 FROM odds_triggers "
                    "WHERE feed=? AND ticker=? AND ask=? AND created_at>? LIMIT 1",
                    (
                        feed,
                        ticker,
                        self._odds_trigger_ask(ask),
                        self._utc(since).isoformat(),
                    ),
                ).fetchone()
                is not None
            )
        return (
            self.conn.execute(
                "SELECT 1 FROM odds_triggers WHERE feed=? AND ticker=? AND ask=? LIMIT 1",
                (feed, ticker, self._odds_trigger_ask(ask)),
            ).fetchone()
            is not None
        )

    def record_odds_trigger(
        self,
        feed: str,
        ticker: str,
        ask: Decimal | str,
        at: datetime | None = None,
        *,
        since: datetime | None = None,
        move: Decimal | None = None,
    ) -> int | None:
        ask_text = self._odds_trigger_ask(ask)
        if self.has_odds_trigger(feed, ticker, ask_text, since=since):
            return None
        cursor = self.conn.execute(
            "INSERT INTO odds_triggers(created_at,feed,ticker,ask,status,move) VALUES(?,?,?,?,?,?)",
            (
                self._utc(at or datetime.now(timezone.utc)).isoformat(),
                feed,
                ticker,
                ask_text,
                "planned",
                None if move is None else str(move),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid) if cursor.lastrowid is not None else None

    def last_odds_trigger_pulled_at(self) -> datetime | None:
        row = self.conn.execute(
            "SELECT MAX(created_at) FROM odds_triggers WHERE status='pulled'"
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return self._utc(datetime.fromisoformat(str(row[0])))

    def last_odds_used(self, at: datetime) -> int | None:
        """The Odds API's x-requests-used as of the last run this UTC month that read it."""
        now = self._utc(at)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        row = self.conn.execute(
            "SELECT odds_used FROM runs WHERE odds_used IS NOT NULL AND ran_at>=? "
            "ORDER BY ran_at DESC,id DESC LIMIT 1",
            (start.isoformat(),),
        ).fetchone()
        return None if row is None else int(row[0])

    def record_credit_gap(self, at: datetime, api_used: int, ledger_used: int) -> None:
        """Credits the API counted that no saved run recorded (a run whose ledger save
        failed). One row per ledger baseline a month; a later sighting of the same
        baseline keeps the larger gap."""
        now = self._utc(at)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).isoformat()
        row = self.conn.execute(
            "SELECT id,api_used FROM credit_gaps WHERE ledger_used=? AND at>=?",
            (ledger_used, start),
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO credit_gaps (at,api_used,ledger_used) VALUES (?,?,?)",
                (now.isoformat(), api_used, ledger_used),
            )
        elif api_used > int(row[1]):
            self.conn.execute(
                "UPDATE credit_gaps SET api_used=?,at=? WHERE id=?",
                (api_used, now.isoformat(), row[0]),
            )
        self.conn.commit()

    def credit_gaps_in_month(self, at: datetime) -> list[tuple[str, int, int]]:
        """(at, api_used, ledger_used) for this UTC month's gaps, newest first."""
        now = self._utc(at)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
        return [
            (str(r[0]), int(r[1]), int(r[2]))
            for r in self.conn.execute(
                "SELECT at,api_used,ledger_used FROM credit_gaps WHERE at>=? AND at<? "
                "ORDER BY at DESC,id DESC",
                (start.isoformat(), end.isoformat()),
            )
        ]

    def credit_gap_month(self, at: datetime) -> int:
        now = self._utc(at)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
        row = self.conn.execute(
            "SELECT COALESCE(SUM(api_used-ledger_used),0) FROM credit_gaps WHERE at>=? AND at<?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row[0])

    def odds_triggers_pulled_today(self, at: datetime | None = None) -> int:
        now = self._utc(at or datetime.now(timezone.utc))
        start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        row = self.conn.execute(
            "SELECT COUNT(*) FROM odds_triggers WHERE status='pulled' "
            "AND created_at>=? AND created_at<?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def odds_triggers_pulled_in_month(self, at: datetime | None = None) -> int:
        """Move-trigger pulls this UTC month (they draw on `odds_move_reserve`)."""
        now = self._utc(at or datetime.now(timezone.utc))
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
        row = self.conn.execute(
            "SELECT COUNT(*) FROM odds_triggers WHERE status='pulled' "
            "AND created_at>=? AND created_at<?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def finish_odds_trigger(self, feed: str, status: str) -> bool:
        if status not in {"pulled", "skipped"}:
            raise ValueError(f"invalid odds trigger status: {status}")
        cursor = self.conn.execute(
            "UPDATE odds_triggers SET status=? WHERE id=("
            "SELECT id FROM odds_triggers WHERE feed=? AND status='planned' "
            "ORDER BY id DESC LIMIT 1)",
            (status, feed),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _max_book_update(updates: dict[str, str]) -> str | None:
        parsed: list[datetime] = []
        for value in updates.values():
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            parsed.append(
                dt.replace(tzinfo=timezone.utc)
                if dt.tzinfo is None
                else dt.astimezone(timezone.utc)
            )
        return max(parsed).isoformat() if parsed else None

    def first_consensus(self, event_id: str) -> dict[str, Decimal]:
        row = self.conn.execute(
            "SELECT created_at FROM odds_snapshots WHERE event_id=? "
            "ORDER BY created_at, id LIMIT 1",
            (event_id,),
        ).fetchone()
        if row is None:
            return {}
        rows = self.conn.execute(
            "SELECT team, prob FROM odds_snapshots WHERE event_id=? AND created_at=? ORDER BY id",
            (event_id, row[0]),
        )
        return {str(team): Decimal(prob) for team, prob in rows}

    def previous_consensus(self, event_id: str, before: datetime) -> dict[str, Decimal]:
        row = self.conn.execute(
            "SELECT created_at FROM odds_snapshots WHERE event_id=? AND created_at < ?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (event_id, self._timestamp_param(before)),
        ).fetchone()
        if row is None:
            return {}
        rows = self.conn.execute(
            "SELECT team, prob FROM odds_snapshots WHERE event_id=? AND created_at=? ORDER BY id",
            (event_id, row[0]),
        )
        return {str(team): Decimal(prob) for team, prob in rows}

    def previous_quote_snapshot(
        self, ticker: str, before: datetime
    ) -> tuple[Decimal | None, Decimal | None] | None:
        row = self.conn.execute(
            "SELECT yes_bid,yes_ask FROM quote_snapshots WHERE ticker=? AND created_at<? "
            "ORDER BY created_at DESC,id DESC LIMIT 1",
            (ticker, self._timestamp_param(before)),
        ).fetchone()
        if row is None:
            return None
        return (
            Decimal(row[0]) if row[0] is not None else None,
            Decimal(row[1]) if row[1] is not None else None,
        )

    def first_quote(self, ticker: str) -> tuple[Decimal | None, Decimal | None] | None:
        row = self.conn.execute(
            "SELECT yes_bid, yes_ask FROM quote_snapshots WHERE ticker=?"
            " ORDER BY created_at, id LIMIT 1",
            (ticker,),
        ).fetchone()
        if row is None:
            return None
        return (
            Decimal(row[0]) if row[0] is not None else None,
            Decimal(row[1]) if row[1] is not None else None,
        )

    def record_blocks(self, blocks: Sequence[Block]) -> int:
        """Change-only: a block equal to the ticker's latest row from the same UTC day
        (reason, detail, rules_version, strategy, event_ticker, position_key) bumps that
        row's seen_count and last_seen_at instead of inserting. Rows never span a UTC day,
        so per-day SUM(seen_count) equals the old per-day COUNT(*)."""
        for block in blocks:
            at = self._utc(block.created_at).isoformat()
            values = (
                block.rules_version,
                block.strategy,
                block.ticker,
                block.event_ticker,
                block.reason,
                block.detail,
                block.position_key,
            )
            latest = None
            if block.ticker:
                latest = self.conn.execute(
                    "SELECT id,created_at,COALESCE(last_seen_at,created_at),rules_version,"
                    "strategy,ticker,event_ticker,reason,detail,position_key FROM blocks "
                    "WHERE ticker=? ORDER BY created_at DESC,id DESC LIMIT 1",
                    (block.ticker,),
                ).fetchone()
            if (
                latest is not None
                and tuple(latest[3:]) == values
                and str(latest[1])[:10] == at[:10]
                and at >= str(latest[2])
            ):
                self.conn.execute(
                    "UPDATE blocks SET seen_count=seen_count+1,last_seen_at=? WHERE id=?",
                    (at, latest[0]),
                )
                continue
            self.conn.execute(
                "INSERT INTO blocks (created_at, rules_version, strategy, ticker, event_ticker,"
                " reason, detail, position_key) VALUES (?,?,?,?,?,?,?,?)",
                (at, *values),
            )
        self.conn.commit()
        return len(blocks)

    def record_quote_snapshots(self, snapshots: Sequence[QuoteSnapshot]) -> int:
        """Change-only: a snapshot equal to the ticker's latest row in all five value
        columns moves that row's last_seen_at instead of inserting, so "the latest quote
        at or before t" is unchanged for every t."""
        for snapshot in snapshots:
            at = self._utc(snapshot.created_at).isoformat()
            values = (
                str(snapshot.yes_bid) if snapshot.yes_bid is not None else None,
                str(snapshot.yes_ask) if snapshot.yes_ask is not None else None,
                str(snapshot.last_price) if snapshot.last_price is not None else None,
                str(snapshot.volume),
                str(snapshot.open_interest),
            )
            latest = self.conn.execute(
                "SELECT id,COALESCE(last_seen_at,created_at),yes_bid,yes_ask,last_price,volume,"
                "open_interest FROM quote_snapshots WHERE ticker=? "
                "ORDER BY created_at DESC,id DESC LIMIT 1",
                (snapshot.ticker,),
            ).fetchone()
            if latest is not None and tuple(latest[2:]) == values and at >= str(latest[1]):
                self.conn.execute(
                    "UPDATE quote_snapshots SET last_seen_at=? WHERE id=?", (at, latest[0])
                )
                continue
            self.conn.execute(
                "INSERT INTO quote_snapshots (created_at, ticker, event_ticker, yes_bid, yes_ask,"
                " last_price, volume, open_interest) VALUES (?,?,?,?,?,?,?,?)",
                (at, snapshot.ticker, snapshot.event_ticker, *values),
            )
        self.conn.commit()
        return len(snapshots)

    def quote_at(self, ticker: str, at: str) -> tuple[str, str] | None:
        """The newest two-sided quote at or before `at` (an ISO timestamp)."""
        row = self.conn.execute(
            "SELECT yes_bid, yes_ask FROM quote_snapshots WHERE ticker=? AND created_at<=?"
            " AND yes_bid IS NOT NULL AND yes_ask IS NOT NULL ORDER BY created_at DESC, id DESC"
            " LIMIT 1",
            (ticker, at),
        ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]))

    def record_market_snapshots(
        self,
        markets: Sequence[Market],
        *,
        at: datetime | None = None,
    ) -> int:
        from prediction_bot.series import SPORTSBOOK_SERIES

        now = self._utc(at or datetime.now(timezone.utc))
        cutoff = now + timedelta(days=8)
        eligible = set(SPORTSBOOK_SERIES)
        recorded = 0
        for market in markets:
            series = market.event_ticker.split("-", 1)[0]
            expiration = market.expected_expiration
            if series not in eligible or expiration is None:
                continue
            expiration = self._utc(expiration)
            if not now <= expiration <= cutoff:
                continue
            previous = self.conn.execute(
                "SELECT yes_bid,yes_ask,open_interest,fetched_at "
                "FROM market_snapshots WHERE ticker=? ORDER BY fetched_at DESC,id DESC LIMIT 1",
                (market.ticker,),
            ).fetchone()
            current_values = (
                market.quote.yes_bid,
                market.quote.yes_ask,
                market.open_interest,
            )
            changed = previous is None or any(
                value != (None if stored is None else Decimal(str(stored)))
                for value, stored in zip(current_values, previous[:3], strict=True)
            )
            heartbeat = True
            if previous is not None:
                try:
                    last_fetched = datetime.fromisoformat(str(previous[3]))
                    heartbeat = now - self._utc(last_fetched) >= timedelta(hours=6)
                except ValueError:
                    heartbeat = True
            if not changed and not heartbeat:
                continue
            self.conn.execute(
                "INSERT INTO market_snapshots "
                "(fetched_at,ticker,event_ticker,series,yes_bid,yes_ask,yes_bid_size,"
                "yes_ask_size,last_price,open_interest,volume,expected_expiration) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now.isoformat(),
                    market.ticker,
                    market.event_ticker,
                    series,
                    None if market.quote.yes_bid is None else str(market.quote.yes_bid),
                    None if market.quote.yes_ask is None else str(market.quote.yes_ask),
                    str(market.quote.yes_bid_size),
                    str(market.quote.yes_ask_size),
                    None if market.last_price is None else str(market.last_price),
                    str(market.open_interest),
                    str(market.volume),
                    expiration.isoformat(),
                ),
            )
            recorded += 1
        if recorded:
            self.conn.commit()
        return recorded

    def record_edge_reviews(self, reviews: Sequence[EdgeReview]) -> int:
        self.conn.executemany(
            "INSERT INTO edge_reviews (created_at, ticker, side, fair_prob, price, gross_edge,"
            " refetched_price, refetched_fair, confirmed, whitelisted, traded, position_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    self._utc(review.created_at).isoformat(),
                    review.ticker,
                    review.side.value,
                    str(review.fair_prob),
                    str(review.price),
                    str(review.gross_edge),
                    str(review.refetched_price) if review.refetched_price is not None else None,
                    str(review.refetched_fair) if review.refetched_fair is not None else None,
                    int(review.confirmed),
                    int(review.whitelisted),
                    int(review.traded),
                    review.position_key,
                )
                for review in reviews
            ],
        )
        self.conn.commit()
        return len(reviews)

    def mark_edge_review_traded(self, sig: Signal) -> None:
        self.conn.execute(
            "UPDATE edge_reviews SET traded=1 WHERE ticker=? AND side=? AND created_at=?",
            (sig.ticker, sig.side.value, self._utc(sig.created_at).isoformat()),
        )
        self.conn.commit()

    def _v2_open_cost(
        self,
        *,
        position_key: str | None = None,
        event_ticker: str | None = None,
        include_v3: bool = False,
    ) -> Decimal:
        if position_key is None and event_ticker is None:
            raise ValueError("position_key or event_ticker is required")
        field = "position_key" if position_key is not None else "event_ticker"
        value = position_key if position_key is not None else event_ticker
        versions = "IN ('v2','v3')" if include_v3 else "='v2'"
        rows = self.conn.execute(
            f"SELECT f.price, f.count, f.fee FROM fills f LEFT JOIN settlements s"
            f" ON s.ticker=f.ticker WHERE s.ticker IS NULL AND f.rules_version {versions}"
            f" AND f.{field}=?",
            (value,),
        )
        fills_cost = sum(
            (Decimal(price) * Decimal(count) + Decimal(fee) for price, count, fee in rows),
            Decimal(0),
        )
        if not include_v3:
            return fills_cost
        order_rows = self.conn.execute(
            f"SELECT price,size,maker_fee FROM paper_orders WHERE status='open' "
            f"AND rules_version='v3' AND {field}=?",
            (value,),
        )
        return fills_cost + sum(
            (Decimal(price) * Decimal(size) + Decimal(fee) for price, size, fee in order_rows),
            Decimal(0),
        )

    def position_cost(self, position_key: str, include_v3: bool = False) -> Decimal:
        return self._v2_open_cost(position_key=position_key, include_v3=include_v3)

    def event_cost(self, event_ticker: str, include_v3: bool = False) -> Decimal:
        return self._v2_open_cost(event_ticker=event_ticker, include_v3=include_v3)

    def held_keys(self, event_ticker: str, include_v3: bool = False) -> set[str]:
        versions = "IN ('v2','v3')" if include_v3 else "='v2'"
        rows = self.conn.execute(
            "SELECT DISTINCT f.position_key FROM fills f LEFT JOIN settlements s"
            f" ON s.ticker=f.ticker WHERE s.ticker IS NULL AND f.rules_version {versions}"
            " AND f.event_ticker=? AND f.position_key IS NOT NULL",
            (event_ticker,),
        )
        keys = {str(row[0]) for row in rows}
        if include_v3:
            orders = self.conn.execute(
                "SELECT DISTINCT position_key FROM paper_orders WHERE status='open' "
                "AND rules_version='v3' AND event_ticker=?",
                (event_ticker,),
            )
            keys.update(str(row[0]) for row in orders)
        return keys

    def has_recent_large_gap_record(self, position_key: str, now: datetime) -> bool:
        end = self._utc(now) - timedelta(hours=2)
        start = self._utc(now) - timedelta(hours=36)
        # A merged blocks row covers [created_at, last_seen_at]. Both ends are real
        # observations and a row never spans a UTC day (gaps < 24h, window 34h), so any
        # overlap with the window holds an observation inside it: same answer as the
        # one-row-per-observation query this replaces.
        row = self.conn.execute(
            "SELECT 1 FROM blocks WHERE position_key=? AND reason IN ('big_edge','large_gap')"
            " AND created_at<=? AND COALESCE(last_seen_at,created_at)>=? UNION ALL "
            "SELECT 1 FROM edge_reviews WHERE position_key=? AND created_at BETWEEN ? AND ? "
            "UNION ALL SELECT 1 FROM signals WHERE position_key=? AND rules_version='v3'"
            " AND tags LIKE '%large_gap%' AND created_at BETWEEN ? AND ? LIMIT 1",
            (
                position_key,
                end.isoformat(),
                start.isoformat(),
                position_key,
                start.isoformat(),
                end.isoformat(),
                position_key,
                start.isoformat(),
                end.isoformat(),
            ),
        ).fetchone()
        return row is not None

    def has_v3_position_activity(self, position_key: str, at: datetime) -> bool:
        et = ZoneInfo("America/New_York")
        local_date = self._utc(at).astimezone(et).date()
        start = datetime.combine(local_date, datetime.min.time(), tzinfo=et).astimezone(
            timezone.utc
        )
        end = datetime.combine(
            local_date + timedelta(days=1), datetime.min.time(), tzinfo=et
        ).astimezone(timezone.utc)
        row = self.conn.execute(
            "SELECT 1 FROM fills f LEFT JOIN settlements s ON s.ticker=f.ticker"
            " WHERE f.position_key=? AND (s.ticker IS NULL OR"
            " (f.created_at>=? AND f.created_at<?) OR"
            " (s.settled_at>=? AND s.settled_at<?)) LIMIT 1",
            (
                position_key,
                start.isoformat(),
                end.isoformat(),
                start.isoformat(),
                end.isoformat(),
            ),
        ).fetchone()
        return row is not None

    def record_run(
        self,
        strategies: Sequence[str],
        scanned: int,
        signals: int,
        filled: int,
        settled: int,
        at: datetime | None = None,
        odds_used: int | None = None,
        odds_remaining: int | None = None,
        trigger_reason: str | None = None,
    ) -> int:
        """Snapshot one engine cycle so the dashboard can chart activity and equity over time."""
        open_cost = sum((p.cost for p in self.positions()), Decimal(0))
        cur = self.conn.execute(
            "INSERT INTO runs (ran_at, strategies, scanned, signals, filled, settled, cash,"
            " open_cost, odds_used, odds_remaining, trigger_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                self._utc(at or datetime.now(timezone.utc)).isoformat(),
                ",".join(strategies),
                scanned,
                signals,
                filled,
                settled,
                str(self.cash),
                str(open_cost),
                odds_used,
                odds_remaining,
                trigger_reason,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def record_shadow_decision(self, sig: Signal, rules_version: str, reason: str = "") -> None:
        commence = sig.commence_time
        created_at = self._utc(sig.created_at)
        if (
            reason
            in {"entry_window", "single_sharp", "sharp_move_follow", "road_dog", "devig_power_only"}
            and sig.position_key is not None
        ):
            existing = self.conn.execute(
                "SELECT 1 FROM shadow_decisions WHERE rules_version IS ? "
                "AND position_key=? AND substr(created_at,1,10)=? "
                "AND would_trade=1 AND reason=? LIMIT 1",
                (
                    rules_version,
                    sig.position_key,
                    created_at.date().isoformat(),
                    reason,
                ),
            ).fetchone()
            if existing is not None:
                return
        window = decision_window(sig.created_at, commence)
        self.conn.execute(
            "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,side,"
            "position_key,would_trade,reason,fair,price,size,commence_time,net_edge,tags,"
            "mid,model_side,devig_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                created_at.isoformat(),
                rules_version,
                window,
                sig.strategy,
                sig.ticker,
                sig.side.value,
                sig.position_key,
                1,
                reason,
                str(sig.fair_prob),
                str(sig.limit_price),
                str(sig.size),
                self._utc(commence).isoformat() if commence else None,
                str(sig.edge)
                if reason in {"single_sharp", "sharp_move_follow", "road_dog", "devig_power_only"}
                else None,
                ",".join(sig.tags) if sig.tags else None,
                *self._model_side_values(sig),
                sig.devig_json,
            ),
        )
        self.conn.commit()

    @staticmethod
    def _model_side_values(sig: Signal) -> tuple[str | None, int | None]:
        """(mid, model_side) for a shadow row: model_side is 1 when fair > the side's mid."""
        if sig.mid is None:
            return None, None
        return str(sig.mid), 1 if sig.fair_prob > sig.mid else 0

    def record_near_miss_decisions(
        self, items: Sequence[tuple[Signal, str]], cap: int = 400
    ) -> int:
        limit = max(0, cap)
        if limit == 0:
            return 0

        deduplicated: dict[
            tuple[str | None, str | None, str, str], tuple[int, Signal, str, datetime]
        ] = {}
        for index, (sig, reason) in enumerate(items):
            created_at = self._utc(sig.created_at)
            key = (
                sig.rules_version,
                sig.position_key,
                created_at.date().isoformat(),
                reason,
            )
            previous = deduplicated.get(key)
            if previous is None or sig.edge > previous[1].edge:
                deduplicated[key] = (index, sig, reason, created_at)

        by_strategy: dict[str, deque[tuple[Signal, str, datetime]]] = {}
        for _, sig, reason, created_at in sorted(
            deduplicated.values(), key=lambda candidate: candidate[0]
        ):
            by_strategy.setdefault(sig.strategy, deque()).append((sig, reason, created_at))
        strategy_order = deque(by_strategy)

        written = 0
        while strategy_order and written < limit:
            strategy = strategy_order.popleft()
            sig, reason, created_at = by_strategy[strategy].popleft()
            key = (
                sig.rules_version,
                sig.position_key,
                created_at.date().isoformat(),
                reason,
            )
            existing = self.conn.execute(
                "SELECT 1 FROM shadow_decisions WHERE rules_version IS ? "
                "AND position_key IS ? AND substr(created_at,1,10)=? "
                "AND reason=? AND would_trade=0 LIMIT 1",
                key,
            ).fetchone()
            if existing is None:
                self.conn.execute(
                    "INSERT INTO shadow_decisions (created_at,rules_version,window,strategy,ticker,"
                    "side,position_key,would_trade,reason,fair,price,size,commence_time,net_edge,"
                    "tags,ask_depth,open_interest,mid,model_side,devig_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        created_at.isoformat(),
                        sig.rules_version,
                        decision_window(sig.created_at, sig.commence_time),
                        sig.strategy,
                        sig.ticker,
                        sig.side.value,
                        sig.position_key,
                        0,
                        reason,
                        str(sig.fair_prob),
                        str(sig.limit_price),
                        str(sig.size),
                        (
                            self._utc(sig.commence_time).isoformat()
                            if sig.commence_time is not None
                            else None
                        ),
                        str(sig.edge),
                        ",".join(sig.tags) if sig.tags else None,
                        str(sig.available_size) if sig.available_size is not None else None,
                        str(sig.open_interest) if sig.open_interest is not None else None,
                        *self._model_side_values(sig),
                        sig.devig_json,
                    ),
                )
                written += 1
            if by_strategy[strategy]:
                strategy_order.append(strategy)
        if written:
            self.conn.commit()
        return written

    def runs(self) -> list[Run]:
        rows = self.conn.execute(
            "SELECT ran_at, strategies, scanned, signals, filled, settled, cash, open_cost"
            " FROM runs ORDER BY id"
        )
        return [Run(r[0], r[1], r[2], r[3], r[4], r[5], Decimal(r[6]), Decimal(r[7])) for r in rows]

    def realized_pnl_since(self, since: datetime) -> Decimal:
        """Sum of settlement PnL booked at or after `since`."""
        rows = self.conn.execute(
            "SELECT pnl FROM settlements WHERE settled_at >= ?", (self._timestamp_param(since),)
        )
        return sum((Decimal(r[0]) for r in rows), Decimal(0))

    def worst_drawdown_since(
        self, since: datetime, lane: Literal["all", "only", "exclude", "sharp"] = "all"
    ) -> Decimal:
        """Lowest running total of settlement PnL since `since`, in settlement order.

        The daily-loss limit uses this rather than the net, so a loss that crossed the limit
        is not masked by a win booked later in the same cycle. `lane` narrows it to the
        underdog lane's own fills (`only`) or to everything else (`exclude`), so each has
        its own daily stop. `sharp` is the sharp lane's own fills; `exclude` leaves out
        both lanes.
        """
        rows = self.conn.execute(
            "SELECT ticker, result, pnl FROM settlements WHERE settled_at >= ? "
            "ORDER BY settled_at, rowid",
            (self._timestamp_param(since),),
        )
        total = low = Decimal(0)
        for ticker, result, pnl in rows.fetchall():
            value = Decimal(pnl)
            if lane == "sharp":
                value = self._sharp_lane_pnl(str(ticker), str(result))
            elif lane != "all":
                lane_pnl = self._underdog_lane_pnl(str(ticker), str(result))
                value = lane_pnl if lane == "only" else value - lane_pnl
                if lane == "exclude":
                    value -= self._sharp_lane_pnl(str(ticker), str(result))
            total += value
            low = min(low, total)
        return low

    def halt_for_day(self, day: str) -> str | None:
        """Reason trading was halted on `day` (YYYY-MM-DD), if a hard stop tripped that day."""
        row = self.conn.execute("SELECT reason FROM halts WHERE day = ?", (day,)).fetchone()
        return None if row is None else str(row[0])

    def record_halt(self, day: str, reason: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO halts (day, reason) VALUES (?, ?)", (day, reason))
        self.conn.commit()

    def strategies(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT strategy FROM (SELECT strategy FROM fills UNION"
            " SELECT strategy FROM signals) ORDER BY strategy"
        )
        return [r[0] for r in rows]

    def performance_by_strategy(self) -> dict[str, Performance]:
        return {name: self.performance(name) for name in self.strategies()}

    def leagues(self) -> list[str]:
        """Kalshi series (ticker prefix, e.g. `KXEPLGAME`) that have fills."""
        rows = self.conn.execute("SELECT DISTINCT ticker FROM fills").fetchall()
        return sorted({r[0].split("-")[0] for r in rows})

    def performance_by_league(self) -> dict[str, Performance]:
        return {name: self.performance(league=name) for name in self.leagues()}

    def performance(self, strategy: str | None = None, league: str | None = None) -> Performance:
        """Whole-book performance, or a slice of it for one `strategy` and/or `league`
        (Kalshi series ticker, e.g. `KXEPLGAME`).

        Settlement PnL is stored per ticker, so per-strategy realized PnL is recomputed
        from that strategy's fills (payout minus cost) rather than read from `settlements`.
        """
        where, args = self._fill_filter(strategy, league)
        pos = self.positions(strategy, league)
        settled = self.conn.execute(
            "SELECT f.side, f.price, f.count, f.fair_prob, s.result, f.fee FROM fills f"
            " JOIN settlements s ON s.ticker = f.ticker WHERE 1=1" + where,
            args,
        ).fetchall()
        fees = sum(
            (
                Decimal(r[0])
                for r in self.conn.execute("SELECT f.fee FROM fills f WHERE 1=1" + where, args)
            ),
            Decimal(0),
        )
        wins = 0
        realized = Decimal(0)
        brier_num = market_num = Decimal(0)
        weight = Decimal(0)
        for side, price, count, fair, result, fee in settled:
            outcome = Decimal(1) if side == result else Decimal(0)
            c = Decimal(count)
            wins += int(outcome == 1)
            realized += outcome * c - Decimal(price) * c - Decimal(fee)
            brier_num += (Decimal(fair) - outcome) ** 2 * c
            market_num += (Decimal(price) - outcome) ** 2 * c
            weight += c
        return Performance(
            cash=self.cash,
            starting_cash=self.starting_cash,
            open_positions=len(pos),
            open_cost=sum((p.cost for p in pos), Decimal(0)),
            settled_count=len(settled),
            realized_pnl=realized,
            fees_paid=fees,
            wins=wins,
            brier_score=(brier_num / weight) if weight else None,
            market_brier_score=(market_num / weight) if weight else None,
        )

    def close(self) -> None:
        self.conn.close()
