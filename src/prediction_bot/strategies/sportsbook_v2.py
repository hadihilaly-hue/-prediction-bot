from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from zoneinfo import ZoneInfo

from prediction_bot.clv import sharp_fairs
from prediction_bot.clv_report import event_of, fee_cents, fee_schedule, summarize_rows
from prediction_bot.config import Settings
from prediction_bot.devig import devig_all, longshot_haircut
from prediction_bot.fees import FixedFee, SeriesFeeCache, fee_for_ticker
from prediction_bot.injuries import (
    ESPN_VERIFIED_SPORTS,
    InjuryClient,
    injury_gate_reasons,
)
from prediction_bot.models import (
    Block,
    EdgeReview,
    MakerShadowCandidate,
    MakerShadowUpdate,
    Market,
    OutcomeSide,
    QuoteSnapshot,
    SharpLaneCandidate,
    Signal,
)
from prediction_bot.odds import KALSHI_SERIES_TO_SPORT, ConsensusOdds, OddsClient, consensus
from prediction_bot.paper.ledger import Ledger
from prediction_bot.settlement_rules import SETTLEMENT_RULES, normalize_rules_text
from prediction_bot.strategies.sportsbook_arb import DRAW_NAMES, SportsbookArbStrategy
from prediction_bot.teams import (
    kalshi_name_ok,
    team_for_code,
    team_for_espn_name,
    team_for_odds_name,
)
from prediction_bot.venues.kalshi import KalshiClient

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
SHARP_BOOKS = frozenset({"pinnacle", "circa", "betonlineag"})


def _devig_json(method_fairs: Mapping[str, Decimal]) -> str:
    """Every devig method's fair for the side, as stored on signals and shadow rows."""
    return json.dumps({name: str(value) for name, value in method_fairs.items()}, sort_keys=True)


def _median(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _parse_time(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None
        else parsed.astimezone(timezone.utc)
    )


def _ticker_date(event_ticker: str) -> date | None:
    match = re.match(r"^[^-]+-(\d{2}[A-Z]{3}\d{2})", event_ticker)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%y%b%d").date()
    except ValueError:
        return None


def _ticker_start_et(event_ticker: str) -> datetime | None:
    match = re.match(r"^KXMLBGAME-(\d{2}[A-Z]{3}\d{2})(\d{4})", event_ticker)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1) + match.group(2), "%y%b%d%H%M").replace(tzinfo=ET)
    except ValueError:
        return None


class SportsbookV2Strategy(SportsbookArbStrategy):
    name = "sportsbook_v2"
    rules_version = "v2"

    def __init__(
        self,
        settings: Settings,
        odds_client: OddsClient | None = None,
        kalshi_client: KalshiClient | None = None,
        ledger: Ledger | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(settings, odds_client)
        self.kalshi = kalshi_client
        self.ledger = ledger
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.fee_cache = (
            SeriesFeeCache(ledger, kalshi_client, self.clock)
            if ledger is not None and kalshi_client is not None
            else None
        )
        self._blocks: list[Block] = []
        self._quotes: list[QuoteSnapshot] = []
        self._reviews: list[EdgeReview] = []
        self._maker_shadows: list[MakerShadowCandidate] = []
        # The sharp lane's view of the practice feed: every side it considered this
        # cycle, and every game it priced (see `_feed_maker_shadows`).
        self._sharp_lane_candidates: list[SharpLaneCandidate] = []
        self._sharp_lane_events: set[str] = set()
        self._event_fees: dict[str, tuple[str, Decimal]] = {}
        self._road_dog_decisions: list[Signal] = []
        self._devig_power_only_decisions: list[Signal] = []
        self._shadow_updates: dict[tuple[str, OutcomeSide], MakerShadowUpdate] = {}
        self._entry_window_decisions: list[Signal] = []
        self._single_sharp_decisions: list[Signal] = []
        self._entry_window_event_tickers: set[str] = set()
        self._near_miss_decisions: list[tuple[Signal, str]] = []
        self._line_move_decisions: list[Signal] = []
        self._feed_pull_candidates: dict[str, int] = {}
        self._injury_skip_logged: set[str] = set()
        self._event_links: dict[str, str] = {}
        self._sizing_cohort: Decimal | None = None
        # Feeds pulled only to measure (Phase 2.5): every event in them is shadow-only.
        self.measure_only_feeds: set[str] = set()
        self._measure_only_events: set[str] = set()
        # Phase 3.2 sharp-move detector (shadow only).
        self._sharp_follow_keys: set[tuple[str, str]] = set()
        self._sharp_follow_decisions: list[Signal] = []
        self._sharp_orderbook_calls = 0

    def seen_blocks(self) -> list[Block]:
        return list(self._blocks)

    def _cohort_clv_cents(self) -> Decimal | None:
        """Mean NET clv_kalshi (cents, after the per-contract taker fee) of this rules
        version's fills, only when the scoreboard rule calls it "supported": 30+ games
        and the game-clustered 95% CI of net clv above 0. Kelly never sizes up on a
        result that loses after fees."""
        if self.ledger is None:
            return None
        if self._sizing_cohort is None:
            schedule = fee_schedule(self.ledger.conn)
            rows = [
                {
                    "clv_kalshi": float(clv),
                    "fee": fee_cents(str(ticker), Decimal(str(price)), "taker", schedule),
                    "event": event_of(str(ticker)),
                    "position_key": position_key,
                }
                for ticker, price, clv, position_key in self.ledger.conn.execute(
                    "SELECT ticker,price,clv_kalshi,position_key FROM fills "
                    "WHERE rules_version=? AND clv_status='ok' AND clv_kalshi IS NOT NULL",
                    (self.rules_version,),
                )
            ]
            summary = summarize_rows(rows)
            self._sizing_cohort = (
                Decimal(str(summary["mean_net"]))
                if summary["verdict"] == "supported" and summary["mean_net"] is not None
                else Decimal(-1)
            )
        return self._sizing_cohort if self._sizing_cohort > 0 else None

    def _stake(self, model_edge: Decimal, effective_price: Decimal, bankroll: Decimal) -> Decimal:
        """Dollars to risk before the position, event, day and cash caps."""
        if self.settings.sizing_mode == "kelly":
            cohort = self._cohort_clv_cents()
            if cohort is not None:
                edge = min(model_edge, cohort / 100 / 2)
                kelly = edge / (1 - effective_price)
                return max(Decimal(0), kelly * self.settings.v2_kelly_fraction * bankroll)
        return self.settings.max_order_notional

    @staticmethod
    def _signal_fee(signal: Signal) -> FixedFee:
        """The series schedule the strategy stamped on a signal (fails closed if missing)."""
        if signal.fee_type is None or signal.fee_multiplier is None:
            raise ValueError(f"signal {signal.ticker} has no series fee schedule")
        return FixedFee(signal.fee_type, signal.fee_multiplier)

    @staticmethod
    def _taker_rate(ticker: str, price: Decimal, fee_type: str, fee_multiplier: Decimal) -> Decimal:
        """Unrounded per-contract taker fee, the cost used in net-edge maths."""
        return fee_for_ticker(
            ticker,
            price,
            Decimal(1),
            "taker",
            schedule=FixedFee(fee_type, fee_multiplier),
            rounding=None,
        )

    def _net_edge_threshold(self, price: Decimal) -> Decimal:
        """v3 asks for `v3_low_price_threshold_multiplier` x the edge below 40c."""
        threshold = self.settings.v2_min_net_edge
        if self.rules_version == "v3" and price < self.settings.v3_low_price_below:
            threshold *= self.settings.v3_low_price_threshold_multiplier
        return threshold

    def _threshold_tags(self, price: Decimal) -> tuple[str, ...]:
        return (
            ("low_price_threshold",)
            if self._net_edge_threshold(price) > self.settings.v2_min_net_edge
            else ()
        )

    def _record_thin_near_miss(
        self,
        market: Market,
        side: OutcomeSide,
        book_probabilities: dict[str, dict[str, dict[str, Decimal]]],
        outcome_id: str,
        sport: str,
        fee_type: str,
        fee_multiplier: Decimal,
        event_ticker: str,
        position_key: str,
        commence: datetime,
        now: datetime,
    ) -> None:
        """Log a `thin_market` row with its edge so the depth rule can be scored on CLV.

        Uses the same reference and fair as the main path but emits no blocks of its
        own; rows whose reference fails (few books, dispersion) are not logged.
        """
        price = market.quote.ask_for(side)
        if price is None:
            return
        reference = self._reference_for_side(book_probabilities, outcome_id, side, sport)
        if reference is None:
            return
        method_fairs, _per_book, _source, book_spread = reference
        if book_spread > self.settings.max_book_spread:
            return
        selected = self._select_fair(method_fairs)
        if selected is None:
            return
        fair_pre = selected
        hours_until_start = Decimal(str((commence - now).total_seconds() / 3600))
        fair = self._fair_after_haircut(fair_pre, hours_until_start)
        net_edge = fair - price - self._taker_rate(market.ticker, price, fee_type, fee_multiplier)
        self._record_near_miss(
            ticker=market.ticker,
            side=side,
            fair=fair,
            price=price,
            net_edge=net_edge,
            event_ticker=event_ticker,
            position_key=position_key,
            commence=commence,
            now=now,
            reason="thin_market",
            devig_json=_devig_json(method_fairs),
            mid=market.quote.mid_for(side),
            ask_depth=market.quote.ask_size_for(side),
            open_interest=market.open_interest,
        )

    # A >=2c move in the devigged sharp fair between two pulls of the same event no
    # more than 48h apart; Kalshi "lagged" when its ask moved less than half as far.
    SHARP_MOVE_MIN = Decimal("0.02")
    SHARP_MOVE_LOOKBACK = timedelta(hours=48)
    SHARP_MOVE_ORDERBOOKS = 20

    def seen_sharp_follow_decisions(self) -> list[Signal]:
        return list(self._sharp_follow_decisions)

    def _previous_sharp_snapshot(
        self, event_ticker: str, now: datetime
    ) -> tuple[datetime, dict[str, dict[str, object]]] | None:
        if self.ledger is None:
            return None
        row = self.ledger.conn.execute(
            "SELECT created_at,book_odds_json FROM odds_snapshots WHERE event_ticker=? "
            "AND book_odds_json IS NOT NULL AND created_at<? AND created_at>=? "
            "ORDER BY created_at DESC,id DESC LIMIT 1",
            (
                event_ticker,
                now.astimezone(timezone.utc).isoformat(),
                (now - self.SHARP_MOVE_LOOKBACK).astimezone(timezone.utc).isoformat(),
            ),
        ).fetchone()
        if row is None:
            return None
        try:
            stored = json.loads(str(row[1]))
            taken = _parse_time(str(row[0]))
        except (TypeError, ValueError):
            return None
        if taken is None or not isinstance(stored, dict):
            return None
        books = {
            str(book): dict(entry["odds"])
            for book, entry in stored.items()
            if isinstance(entry, dict) and isinstance(entry.get("odds"), dict)
        }
        return taken, books

    def _side_ask_at(self, ticker: str, side: OutcomeSide, at: datetime) -> Decimal | None:
        if self.ledger is None:
            return None
        row = self.ledger.conn.execute(
            "SELECT yes_bid,yes_ask FROM market_snapshots WHERE ticker=? AND fetched_at<=? "
            "ORDER BY fetched_at DESC,id DESC LIMIT 1",
            (ticker, at.astimezone(timezone.utc).isoformat()),
        ).fetchone()
        if row is None:
            return None
        bid, ask = row
        if side is OutcomeSide.yes:
            return Decimal(str(ask)) if ask is not None else None
        return Decimal(1) - Decimal(str(bid)) if bid is not None else None

    def _detect_sharp_moves(
        self,
        *,
        sport: str,
        event_ticker: str,
        game: ConsensusOdds,
        legs: Sequence[Market],
        ids_by_ticker: Mapping[str, str],
        team_ids: set[str],
        fee_type: str,
        fee_multiplier: Decimal,
        commence: datetime,
        now: datetime,
    ) -> None:
        """Log `sharp_move` near misses and mark lagged sides for `sharp_move_follow`."""
        previous = self._previous_sharp_snapshot(event_ticker, now)
        if previous is None:
            return
        taken, previous_books = previous
        before = sharp_fairs(sport, previous_books)
        after = sharp_fairs(sport, game.book_odds)
        if before is None or after is None or before[1] != after[1]:
            return  # different reference books would make a fake move
        three_way = "draw" in ids_by_ticker.values()
        for market in legs:
            outcome = ids_by_ticker[market.ticker]
            if outcome not in before[0] or outcome not in after[0]:
                continue
            delta = after[0][outcome] - before[0][outcome]
            if abs(delta) < self.SHARP_MOVE_MIN:
                continue
            side = OutcomeSide.yes if delta > 0 else OutcomeSide.no
            move = abs(delta)
            fair = after[0][outcome] if side is OutcomeSide.yes else 1 - after[0][outcome]
            quote = market.quote
            if self.kalshi is not None and self._sharp_orderbook_calls < self.SHARP_MOVE_ORDERBOOKS:
                self._sharp_orderbook_calls += 1
                try:
                    quote = self.kalshi.get_orderbook(market.ticker)
                except Exception:
                    log.exception("%s: sharp-move orderbook fetch failed", self.name)
            ask_now = quote.ask_for(side)
            if ask_now is None:
                continue
            ask_before = self._side_ask_at(market.ticker, side, taken)
            lagged = ask_before is not None and ask_now - ask_before < move / 2
            position_outcome = (
                outcome
                if side is OutcomeSide.yes
                else f"not:{outcome}"
                if three_way
                else next((t for t in team_ids if t != outcome), outcome)
            )
            self._record_near_miss(
                ticker=market.ticker,
                side=side,
                fair=fair,
                price=ask_now,
                net_edge=fair
                - ask_now
                - self._taker_rate(market.ticker, ask_now, fee_type, fee_multiplier),
                event_ticker=event_ticker,
                position_key=f"{event_ticker}:{position_outcome}",
                commence=commence,
                now=now,
                reason="sharp_move",
                tags=(
                    f"move_{int((move * 100).to_integral_value())}",
                    "kalshi_unknown"
                    if ask_before is None
                    else "kalshi_lagged"
                    if lagged
                    else "kalshi_followed",
                ),
                mid=quote.mid_for(side),
                ask_depth=quote.ask_size_for(side),
                open_interest=market.open_interest,
            )
            if lagged:
                self._sharp_follow_keys.add((market.ticker, side.value))

    def seen_event_links(self) -> dict[str, str]:
        """Odds API event id -> Kalshi event ticker for games matched in the last evaluate."""
        return dict(self._event_links)

    def seen_quotes(self) -> list[QuoteSnapshot]:
        return list(self._quotes)

    def seen_edge_reviews(self) -> list[EdgeReview]:
        return list(self._reviews)

    def seen_maker_shadows(self) -> list[MakerShadowCandidate]:
        return list(self._maker_shadows)

    def seen_sharp_lane_candidates(self) -> list[SharpLaneCandidate]:
        return list(self._sharp_lane_candidates)

    def seen_sharp_lane_events(self) -> set[str]:
        return set(self._sharp_lane_events)

    def seen_maker_shadow_updates(self) -> list[MakerShadowUpdate]:
        return list(self._shadow_updates.values())

    def seen_shadow_decisions(self) -> list[Signal]:
        return list(self._entry_window_decisions)

    def seen_single_sharp_decisions(self) -> list[Signal]:
        decisions: list[Signal] = []
        index_by_position: dict[str, int] = {}
        for signal in self._single_sharp_decisions:
            if signal.position_key is None:
                decisions.append(signal)
                continue
            index = index_by_position.get(signal.position_key)
            if index is None:
                index_by_position[signal.position_key] = len(decisions)
                decisions.append(signal)
            elif signal.edge > decisions[index].edge:
                decisions[index] = signal
        return decisions

    def seen_near_miss_decisions(self) -> list[tuple[Signal, str]]:
        return list(self._near_miss_decisions)

    def _record_near_miss(
        self,
        *,
        ticker: str,
        side: OutcomeSide,
        fair: Decimal,
        price: Decimal,
        net_edge: Decimal,
        event_ticker: str,
        position_key: str,
        commence: datetime,
        now: datetime,
        reason: str | None = None,
        tags: tuple[str, ...] = (),
        ask_depth: Decimal | None = None,
        open_interest: Decimal | None = None,
        mid: Decimal | None = None,
        devig_json: str | None = None,
    ) -> None:
        """Queue a blocked candidate for near-miss CLV scoring.

        `reason` names a gate other than the edge itself (`price_floor`, `thin_market`);
        otherwise the row is an `entry_window` or `net_edge` near miss as before.
        """
        if reason is None:
            reason = (
                "entry_window" if event_ticker in self._entry_window_event_tickers else "net_edge"
            )
        if event_ticker in self._measure_only_events:
            tags = (*tags, "measure_only")
        self._near_miss_decisions.append(
            (
                Signal(
                    strategy=self.name,
                    ticker=ticker,
                    side=side,
                    fair_prob=fair,
                    limit_price=price,
                    edge=net_edge,
                    size=Decimal(0),
                    created_at=now,
                    rules_version=self.rules_version,
                    position_key=position_key,
                    event_ticker=event_ticker,
                    commence_time=commence,
                    tags=tags or None,
                    available_size=ask_depth,
                    open_interest=open_interest,
                    mid=mid,
                    devig_json=devig_json,
                ),
                reason,
            )
        )

    def seen_line_move_decisions(self) -> list[Signal]:
        return list(self._line_move_decisions)

    def seen_feed_pulls(self) -> dict[str, int]:
        return dict(self._feed_pull_candidates)

    def _finish_feed_pulls(self, signals: Sequence[Signal]) -> None:
        counts = Counter({feed: 0 for feed in self._fetched_feeds})
        for block in self._blocks:
            if block.reason != "net_edge" or block.event_ticker in self._entry_window_event_tickers:
                continue
            feed = KALSHI_SERIES_TO_SPORT.get(block.event_ticker.split("-", 1)[0])
            if feed is not None and feed in counts:
                counts[feed] += 1
        for signal in signals:
            if (
                signal.event_ticker is None
                or signal.event_ticker in self._entry_window_event_tickers
            ):
                continue
            feed = KALSHI_SERIES_TO_SPORT.get(signal.event_ticker.split("-", 1)[0])
            if feed is not None and feed in counts:
                counts[feed] += 1
        self._feed_pull_candidates = dict(counts)

    def _record_line_move(
        self,
        event_ticker: str,
        game: ConsensusOdds,
        legs: Sequence[Market],
        ids_by_ticker: dict[str, str],
        names_by_id: dict[str, str],
        commence: datetime,
        now: datetime,
    ) -> None:
        if self.ledger is None:
            return
        previous = self.ledger.previous_consensus(game.event_id, now)
        if not previous:
            return
        ids = set(ids_by_ticker.values())
        for market in legs:
            outcome_id = ids_by_ticker[market.ticker]
            team_name = names_by_id.get(outcome_id)
            current_team_prob = game.probs.get(team_name or "")
            previous_team_prob = previous.get(team_name or "")
            quote = self.ledger.previous_quote_snapshot(market.ticker, now)
            if (
                team_name is None
                or current_team_prob is None
                or previous_team_prob is None
                or quote is None
                or market.quote.yes_bid is None
                or market.quote.yes_ask is None
                or quote[0] is None
                or quote[1] is None
            ):
                continue
            reference_delta = current_team_prob - previous_team_prob
            if abs(reference_delta) < self.settings.exp_line_move_points:
                continue
            current_yes_mid = (market.quote.yes_bid + market.quote.yes_ask) / 2
            previous_yes_mid = (quote[0] + quote[1]) / 2
            side = OutcomeSide.yes if reference_delta > 0 else OutcomeSide.no
            current_mid = (
                current_yes_mid if side is OutcomeSide.yes else Decimal(1) - current_yes_mid
            )
            previous_mid = (
                previous_yes_mid if side is OutcomeSide.yes else Decimal(1) - previous_yes_mid
            )
            directional_move = current_mid - previous_mid
            if directional_move >= abs(reference_delta) / 3:
                continue
            if side is OutcomeSide.yes:
                position_outcome = outcome_id
                side_fair = current_team_prob
            elif "draw" not in ids:
                position_outcome = next(
                    (team_id for team_id in ids if team_id != outcome_id), outcome_id
                )
                side_fair = Decimal(1) - current_team_prob
            else:
                position_outcome = f"not:{outcome_id}"
                side_fair = Decimal(1) - current_team_prob
            position_key = f"{event_ticker}:{position_outcome}"
            if any(sig.position_key == position_key for sig in self._line_move_decisions):
                continue
            # Priced at the side's ask: a follower would have to cross the spread.
            ask = market.quote.ask_for(side)
            if ask is None:
                continue
            self._line_move_decisions.append(
                Signal(
                    strategy="line_move_follower",
                    ticker=market.ticker,
                    side=side,
                    fair_prob=side_fair,
                    limit_price=ask,
                    edge=abs(reference_delta),
                    size=Decimal(1),
                    rationale=(
                        f"reference moved {reference_delta:+.3f}; Kalshi side moved "
                        f"{directional_move:+.3f} in that direction"
                    ),
                    created_at=now,
                    rules_version="v2",
                    position_key=position_key,
                    event_ticker=event_ticker,
                    tags=("line_move_follower",),
                    commence_time=commence,
                    mid=current_mid,
                )
            )

    def _select_fair(self, side_fairs: Mapping[str, Decimal]) -> Decimal | None:
        """The side's fair under `v3_devig_method` from per-method fairs for that side.

        `conservative` (default): the lower of power and Shin for the side bought;
        `worst_case`: the lowest of every method; otherwise the named method. v1/v2
        always take the lowest."""
        if not side_fairs:
            return None
        method = self.settings.v3_devig_method
        if self.rules_version != "v3" or method == "worst_case":
            return min(side_fairs.values())
        if method == "conservative":
            chosen = [side_fairs[m] for m in ("power", "shin") if m in side_fairs]
            return min(chosen) if chosen else None
        return side_fairs.get(method)

    def _road_dog_trades(self, road_dog_candidate: bool) -> bool:
        """Only `exp_road_dog_mode=trade` lets a road dog bypass the net-edge threshold."""
        return road_dog_candidate and self.settings.exp_road_dog_mode == "trade"

    def _record_side_shadow(
        self,
        bucket: list[Signal],
        *,
        reason_tag: str,
        ticker: str,
        side: OutcomeSide,
        fair: Decimal,
        price: Decimal,
        net_edge: Decimal,
        event_ticker: str,
        position_key: str,
        commence: datetime,
        now: datetime,
        mid: Decimal | None,
        devig_json: str | None,
    ) -> None:
        """Queue a would-trade shadow row (road_dog / devig_power_only): no signal is
        emitted, but the decision gets a CLV. One per position per scan."""
        if any(sig.position_key == position_key for sig in bucket):
            return
        bucket.append(
            Signal(
                strategy=self.name,
                ticker=ticker,
                side=side,
                fair_prob=fair,
                limit_price=price,
                edge=net_edge,
                size=Decimal(0),
                created_at=now,
                rules_version=self.rules_version,
                position_key=position_key,
                event_ticker=event_ticker,
                commence_time=commence,
                tags=(reason_tag,),
                mid=mid,
                devig_json=devig_json,
            )
        )

    def seen_road_dog_decisions(self) -> list[Signal]:
        return list(self._road_dog_decisions)

    def seen_devig_power_only_decisions(self) -> list[Signal]:
        return list(self._devig_power_only_decisions)

    def _road_dog_candidate(
        self,
        sport: str,
        event_ticker: str,
        game: ConsensusOdds,
        commence: datetime,
        outcome_id: str,
        side: OutcomeSide,
        price: Decimal,
        net_edge: Decimal,
        now: datetime,
    ) -> bool:
        if (
            not self.settings.exp_road_dog_enabled
            or self.settings.exp_road_dog_mode == "off"
            or net_edge < 0
        ):
            return False
        if not Decimal("0.15") <= price <= Decimal("0.45"):
            return False
        hours = Decimal(str((commence - now).total_seconds() / 3600))
        if not Decimal("72") <= hours <= Decimal("168"):
            return False
        away_id = team_for_odds_name(sport, game.away_team)
        home_id = team_for_odds_name(sport, game.home_team)
        if away_id is None or home_id is None:
            return False
        selected_outcome = (
            outcome_id
            if side is OutcomeSide.yes
            else home_id
            if outcome_id == away_id
            else away_id
            if outcome_id == home_id
            else f"not:{outcome_id}"
        )
        if selected_outcome != away_id:
            return False
        start_et = commence.astimezone(ET)
        attention = (
            19 <= start_et.hour <= 23
            or (sport == "americanfootball_nfl" and start_et.weekday() in {0, 3})
            or event_ticker.casefold()
            in {event.casefold() for event in self.settings.exp_road_dog_high_attention_events}
        )
        team_names = {game.home_team.casefold(), game.away_team.casefold()}
        team_ids = {home_id, away_id}
        for rivalry in self.settings.exp_road_dog_rivalries:
            pair = [
                token.strip()
                for token in re.split(r"\s*(?:,|;|:|\||\bvs\.?\b|-)\s*", rivalry, flags=re.I)
                if token.strip()
            ]
            if len(pair) == 2:
                rivalry_ids: set[str] = set()
                for token in pair:
                    team_id = team_for_odds_name(sport, token) or team_for_code(
                        event_ticker.split("-", 1)[0], token.upper()
                    )
                    if team_id in team_ids:
                        rivalry_ids.add(team_id)
                    elif token.casefold() in team_names:
                        rivalry_ids.add(token.casefold())
                if rivalry_ids == team_ids:
                    attention = True
        return attention

    def _block(
        self,
        reason: str,
        event_ticker: str,
        ticker: str,
        detail: str = "",
        position_key: str | None = None,
    ) -> None:
        block = Block(
            reason=reason,
            strategy=self.name,
            ticker=ticker,
            event_ticker=event_ticker,
            detail=detail,
            rules_version=self.rules_version,
            created_at=self.clock(),
            position_key=position_key,
        )
        self._blocks.append(block)
        log.info("BLOCK %s %s %s: %s", self.name, event_ticker, reason, detail)

    def _injury_gate_check(
        self,
        event_ticker: str,
        position_key: str,
        ticker: str,
        client: InjuryClient | None,
    ) -> tuple[bool, bool]:
        """Pre-entry injury gate: returns (blocked, would_block).

        Only sports with a verified ESPN feed are checked; anything else
        records injury_gate_skipped in the block detail (once per event per
        run) so coverage stays visible. 'off' mode does nothing at all. In
        'log' mode a triggered reason writes an injury_gate block row but lets
        the trade through tagged injury_gate_would_block; 'block' mode blocks
        injury_uncertain_own, and injury_uncertain_opp only when
        injury_gate_block_opponent is on.
        """
        mode = self.settings.injury_gate
        if mode == "off" or client is None:
            return False, False

        def skip(why: str) -> tuple[bool, bool]:
            if event_ticker not in self._injury_skip_logged:
                self._injury_skip_logged.add(event_ticker)
                self._block("injury_gate", event_ticker, ticker, why, position_key)
            return False, False

        sport = KALSHI_SERIES_TO_SPORT.get(event_ticker.split("-", 1)[0])
        if sport not in ESPN_VERIFIED_SPORTS:
            return skip(f"injury_gate_skipped:{sport}")
        outcome = position_key.removeprefix(f"{event_ticker}:")
        if outcome.startswith("not:"):
            return skip("injury_gate_skipped:multi_outcome")
        team_ids: set[str] = set()
        if self.ledger is not None:
            _sport, team_ids = self.ledger.event_teams(event_ticker)
        opponent = next((team for team in team_ids if team != outcome), None)
        entries = client.fetch_injuries(sport)
        own_entries = [e for e in entries if team_for_espn_name(sport, e.team) == outcome]
        opp_entries = [
            e
            for e in entries
            if opponent is not None and team_for_espn_name(sport, e.team) == opponent
        ]
        blocked = False
        would_block = False
        for reason, detail in injury_gate_reasons(sport, own_entries, opp_entries):
            hard_block = mode == "block" and (
                reason == "injury_uncertain_own" or self.settings.injury_gate_block_opponent
            )
            self._block(
                "injury_gate",
                event_ticker,
                ticker,
                f"{reason}: {detail}",
                position_key,
            )
            if hard_block:
                blocked = True
            else:
                would_block = True
        return blocked, would_block

    def _in_play_reasons(
        self,
        event_ticker: str,
        game: ConsensusOdds,
        commence: datetime,
        legs: Sequence[Market],
        now: datetime,
    ) -> list[tuple[str, str]]:
        reasons: list[tuple[str, str]] = []
        if now >= commence:
            reasons.append(("in_play:commence_past", "commence time has passed"))
        for book, update in game.book_updates.items():
            updated_at = _parse_time(update)
            if updated_at is not None and updated_at > commence:
                reasons.append(("in_play:book_updated_after_start", book))
                break
        first = self.ledger.first_consensus(game.event_id) if self.ledger else {}
        for name, prob in game.probs.items():
            original = first.get(name)
            if (
                original is not None
                and self.settings.in_play_first_consensus_min
                <= original
                <= self.settings.in_play_first_consensus_max
                and (
                    prob <= self.settings.in_play_consensus_low
                    or prob >= self.settings.in_play_consensus_high
                )
            ):
                reasons.append(("in_play:consensus_extreme", name))
                break
        for market in legs:
            initial = self.ledger.first_quote(market.ticker) if self.ledger else None
            if initial is None:
                continue
            first_bid, first_ask = initial
            current_asks = (
                (market.quote.yes_ask, first_ask),
                (
                    Decimal(1) - market.quote.yes_bid if market.quote.yes_bid is not None else None,
                    Decimal(1) - first_bid if first_bid is not None else None,
                ),
            )
            for current, original in current_asks:
                if (
                    current is not None
                    and original is not None
                    and self.settings.in_play_kalshi_price_min
                    < original
                    < self.settings.in_play_kalshi_price_max
                    and (
                        current <= self.settings.in_play_kalshi_price_min
                        or current >= self.settings.in_play_kalshi_price_max
                    )
                ):
                    reasons.append(("in_play:kalshi_extreme", market.ticker))
                    break
        previous = self.ledger.previous_consensus(game.event_id, now) if self.ledger else {}
        if any(
            abs(prob - previous[name]) > self.settings.in_play_consensus_jump
            for name, prob in game.probs.items()
            if name in previous
        ):
            reasons.append(("in_play:consensus_jump", game.event_id))
        return reasons

    def _start_mismatch(
        self, event_ticker: str, legs: Sequence[Market], commence: datetime
    ) -> str | None:
        """Check ticker timing; Kalshi expected_expiration approximates game end."""
        ticker_date = _ticker_date(event_ticker)
        commence_et = commence.astimezone(ET)
        if ticker_date is None or commence_et.date() not in (
            ticker_date,
            ticker_date + timedelta(days=1),
        ):
            return "ticker date differs from ET commence date"
        if event_ticker.startswith("KXMLBGAME-"):
            encoded = _ticker_start_et(event_ticker)
            if (
                encoded is not None
                and abs((encoded.astimezone(timezone.utc) - commence).total_seconds()) > 3600
            ):
                return "MLB ticker start differs from commence by more than 60 minutes"
        # Kalshi's expected expiration is an approximate game-end timestamp.
        for market in legs:
            if market.expected_expiration is None:
                continue
            expiry = _parse_time(market.expected_expiration)
            if expiry is None or expiry <= commence or expiry > commence + timedelta(hours=6):
                return "Kalshi expected expiration is outside the allowed game-end window"
        return None

    def _match_games(
        self, sport: str, team_ids: set[str], ticker_date: date
    ) -> list[ConsensusOdds]:
        matches: list[ConsensusOdds] = []
        for game in self.games_for(sport):
            home = team_for_odds_name(sport, game.home_team)
            away = team_for_odds_name(sport, game.away_team)
            commence = _parse_time(game.commence_time)
            if home is None or away is None or commence is None:
                continue
            game_date = commence.astimezone(ET).date()
            if {home, away} == team_ids and game_date in (
                ticker_date,
                ticker_date + timedelta(days=1),
            ):
                matches.append(game)
        return matches

    @staticmethod
    def _book_probabilities(
        sport: str, game: ConsensusOdds, expected_outcomes: set[str]
    ) -> dict[str, dict[str, dict[str, Decimal]]]:
        books: dict[str, dict[str, dict[str, Decimal]]] = {}
        for bookmaker, odds in game.book_odds.items():
            try:
                methods = devig_all(odds)
            except (ValueError, ArithmeticError):
                continue
            mapped: dict[str, dict[str, Decimal]] = {}
            valid = True
            for method, probabilities in methods.items():
                for name, probability in probabilities.items():
                    outcome = (
                        "draw"
                        if name.strip().lower() in DRAW_NAMES
                        else team_for_odds_name(sport, name)
                    )
                    if outcome not in expected_outcomes:
                        valid = False
                        break
                    mapped.setdefault(outcome, {})[method] = probability
                if not valid:
                    break
            if valid and set(mapped) == expected_outcomes:
                books[bookmaker] = mapped
        return books

    def _reference_for_side(
        self,
        books: dict[str, dict[str, dict[str, Decimal]]],
        outcome: str,
        side: OutcomeSide,
        sport: str,
    ) -> tuple[dict[str, Decimal], dict[str, dict[str, Decimal]], str, Decimal] | None:
        if self.rules_version == "v3":
            return self._v3_reference_for_side(books, outcome, side)
        side_books: dict[str, dict[str, Decimal]] = {}
        for bookmaker, outcomes in books.items():
            probabilities = outcomes.get(outcome)
            if probabilities is None:
                continue
            side_books[bookmaker] = {
                method: probability if side is OutcomeSide.yes else Decimal(1) - probability
                for method, probability in probabilities.items()
            }
        minimum = self.settings.min_books_by_sport.get(sport, self.settings.min_books)
        multiplicative = {
            bookmaker: values["multiplicative"]
            for bookmaker, values in side_books.items()
            if "multiplicative" in values
        }
        if len(multiplicative) < minimum:
            return None
        spread = max(multiplicative.values()) - min(multiplicative.values())
        source = "pinnacle" if "pinnacle" in side_books else "median"
        methods = (
            set(side_books["pinnacle"])
            if source == "pinnacle"
            else {method for values in side_books.values() for method in values}
        )
        reference = {
            method: side_books["pinnacle"][method]
            if source == "pinnacle"
            else _median([values[method] for values in side_books.values() if method in values])
            for method in methods
        }
        per_book = {
            bookmaker: values
            for bookmaker, values in side_books.items()
            if "multiplicative" in values
        }
        return reference, per_book, source, spread

    @staticmethod
    def _sharp_dispersion(side_books: dict[str, dict[str, Decimal]]) -> Decimal:
        sharp = [
            values["multiplicative"]
            for bookmaker, values in side_books.items()
            if bookmaker in SHARP_BOOKS and "multiplicative" in values
        ]
        return max(sharp) - min(sharp) if len(sharp) >= 2 else Decimal(0)

    def _v3_reference_for_side(
        self,
        books: dict[str, dict[str, dict[str, Decimal]]],
        outcome: str,
        side: OutcomeSide,
    ) -> tuple[dict[str, Decimal], dict[str, dict[str, Decimal]], str, Decimal] | None:
        side_books: dict[str, dict[str, Decimal]] = {}
        for bookmaker, outcomes in books.items():
            probabilities = outcomes.get(outcome)
            if probabilities is None:
                continue
            side_books[bookmaker] = {
                method: probability if side is OutcomeSide.yes else Decimal(1) - probability
                for method, probability in probabilities.items()
            }

        reference_books: dict[str, dict[str, Decimal]]
        if "pinnacle" in side_books:
            reference_books = {"pinnacle": side_books["pinnacle"]}
            source = "pinnacle"
        else:
            sharp_books = {
                bookmaker: values
                for bookmaker, values in side_books.items()
                if bookmaker in SHARP_BOOKS
            }
            if sharp_books:
                reference_books = sharp_books
                source = "sharp_median"
            else:
                if not self.settings.v3_allow_soft_reference:
                    return None
                soft_books: dict[str, dict[str, Decimal]] = {
                    bookmaker: side_books[bookmaker]
                    for bookmaker in ("draftkings", "fanduel")
                    if bookmaker in side_books
                }
                if not soft_books:
                    return None
                reference_books = soft_books
                source = "soft_reference"

        methods = set.intersection(*(set(values) for values in reference_books.values()))
        reference = {
            method: (
                next(iter(reference_books.values()))[method]
                if len(reference_books) == 1
                else _median([values[method] for values in reference_books.values()])
            )
            for method in methods
        }
        if not reference:
            return None
        spread = self._sharp_dispersion(side_books)
        if source == "soft_reference":
            multiplicative = [
                values["multiplicative"]
                for values in side_books.values()
                if "multiplicative" in values
            ]
            spread = (
                max(multiplicative) - min(multiplicative)
                if len(multiplicative) >= 2
                else Decimal(0)
            )
        return reference, side_books, source, spread

    def _fresh_books(
        self,
        game: ConsensusOdds,
        books: dict[str, dict[str, dict[str, Decimal]]],
        now: datetime,
    ) -> tuple[dict[str, dict[str, dict[str, Decimal]]], bool]:
        """Drop books whose line is older than `v3_max_book_age_hours`.

        v5 Phase 7.1d: fail closed. A book with no `last_update`, or one that can't be
        parsed, has an unknown age and is treated as stale rather than fresh.
        """
        cutoff = timedelta(hours=float(self.settings.v3_max_book_age_hours))
        stale = set()
        for bookmaker in books:
            updated_at = _parse_time(game.book_updates.get(bookmaker))
            if updated_at is None or now - updated_at > cutoff:
                stale.add(bookmaker)
        return (
            {bookmaker: values for bookmaker, values in books.items() if bookmaker not in stale},
            bool(stale),
        )

    def _fair_after_haircut(self, fair: Decimal, hours_until_start: Decimal) -> Decimal:
        if self.rules_version != "v3":
            return longshot_haircut(fair, hours_until_start, self.settings.longshot_haircut)
        mode = self.settings.v3_longshot_haircut
        return fair if mode == "off" else longshot_haircut(fair, hours_until_start, mode)

    def _set_shadow_update(
        self, market: Market, side: OutcomeSide, at: datetime, fair: Decimal | None = None
    ) -> None:
        key = (market.ticker, side)
        previous = self._shadow_updates.get(key)
        self._shadow_updates[key] = MakerShadowUpdate(
            at=at,
            ticker=market.ticker,
            side=side,
            ask=market.quote.ask_for(side),
            last_price=market.last_price,
            fair=fair if fair is not None else previous.fair if previous else None,
        )

    # Near-miss reasons that are a gate the taker path applies (sharp_move is an
    # observation, not a gate).
    MAKER_FEED_GATES = ("net_edge", "entry_window", "price_floor", "thin_market")

    def _feed_maker_shadows(
        self,
        markets: Sequence[Market],
        candidates: Mapping[str, Sequence[Signal]],
        entry_window_events: set[str],
        now: datetime,
    ) -> None:
        """Maker shadows from every evaluated side the model favours, not only taker
        signals (PR 2). A side qualifies when fair > its mid (model_side = 1) and
        fair - maker price - maker fee >= v3_maker_shadow_min_edge, in any window and
        whatever the taker threshold, entry window, price floor and depth gates say;
        tags name the gates that would have blocked a taker entry. One shadow per
        position (the best edge); the ledger keeps at most one open per position_key.
        Price rule, TTL and queue are as before: join the bid at a 1c spread, bid + 1c
        otherwise; queue_ahead from this scan's quote (an orderbook snapshot replaces
        it only when it is under 5 minutes old). Size is one contract: the evidence is
        per contract."""
        if self.rules_version != "v3":
            return
        by_ticker = {market.ticker: market for market in markets}
        sides: list[tuple[Signal, str | None]] = [
            (sig, reason)
            for sig, reason in self._near_miss_decisions
            if reason in self.MAKER_FEED_GATES
        ]
        sides += [(sig, None) for signals in candidates.values() for sig in signals]
        best: dict[str, tuple[Decimal, MakerShadowCandidate]] = {}
        for sig, reason in sides:
            if sig.event_ticker is not None:
                self._sharp_lane_events.add(sig.event_ticker)
            market = by_ticker.get(sig.ticker)
            fees = self._event_fees.get(sig.event_ticker or "")
            if (
                market is None
                or fees is None
                or sig.position_key is None
                or sig.event_ticker is None
                or sig.commence_time is None
                or sig.mid is None
                or sig.fair_prob <= sig.mid
            ):
                continue
            bid = market.quote.bid_for(sig.side)
            ask = market.quote.ask_for(sig.side)
            self._add_sharp_lane_candidate(sig, reason, market, fees, entry_window_events, now)
            shadow_price: Decimal | None = None
            price_rule: str | None = None
            if self.settings.v3_execution == "maker_first" and sig.maker_price is not None:
                shadow_price, price_rule = sig.maker_price, "maker_first"
            elif bid is not None and ask is not None:
                if ask - bid >= Decimal("0.02"):
                    shadow_price, price_rule = bid + Decimal("0.01"), "bid_plus_1"
                elif ask - bid == Decimal("0.01"):
                    shadow_price, price_rule = bid, "at_bid"
            if shadow_price is None or ask is None or bid is None or shadow_price >= ask:
                continue
            schedule = FixedFee(*fees)
            maker_rate = fee_for_ticker(
                sig.ticker, shadow_price, Decimal(1), "maker", schedule=schedule, rounding=None
            )
            edge = sig.fair_prob - shadow_price - maker_rate
            if edge < self.settings.v3_maker_shadow_min_edge:
                continue
            buffer = self.settings.kickoff_buffer_minutes.get(
                KALSHI_SERIES_TO_SPORT.get(sig.event_ticker.split("-", 1)[0], ""),
                self.settings.kickoff_buffer_default_minutes,
            )
            expires_at = min(
                sig.commence_time - timedelta(minutes=buffer),
                now + timedelta(minutes=self.settings.v3_maker_ttl_minutes),
            )
            if expires_at <= now:
                continue
            taker_price = market.quote.ask_for(sig.side) or ask
            blocked = {
                "net_edge": sig.edge < self._net_edge_threshold(taker_price),
                "entry_window": sig.event_ticker in entry_window_events,
                "price_floor": taker_price < self.settings.v2_price_floor,
                "thin_market": reason == "thin_market",
            }
            tags = tuple(f"blocked_{gate}" for gate, hit in blocked.items() if hit) or (
                "taker_pass",
            )
            queue_ahead = Decimal(0) if shadow_price > bid else market.quote.bid_size_for(sig.side)
            candidate = MakerShadowCandidate(
                created_at=now,
                ticker=sig.ticker,
                side=sig.side,
                event_ticker=sig.event_ticker,
                position_key=sig.position_key,
                price=shadow_price,
                size=Decimal(1),
                fair=sig.fair_prob,
                maker_fee=fee_for_ticker(
                    sig.ticker,
                    shadow_price,
                    Decimal(1),
                    "maker",
                    schedule=schedule,
                    rounding=self.settings.fee_rounding,
                ),
                expires_at=expires_at,
                commence_time=sig.commence_time,
                rules_version=self.rules_version,
                queue_ahead=queue_ahead,
                maker_price_rule=price_rule,
                tags=tags,
                origin="maker_feed",
            )
            previous = best.get(sig.position_key)
            if previous is None or edge > previous[0]:
                best[sig.position_key] = (edge, candidate)
        self._maker_shadows.extend(candidate for _edge, candidate in best.values())

    def _add_sharp_lane_candidate(
        self,
        sig: Signal,
        reason: str | None,
        market: Market,
        fees: tuple[str, Decimal],
        entry_window_events: set[str],
        now: datetime,
    ) -> None:
        """Hand a side the practice feed considered to the sharp lane, with the taker
        gates tagged exactly as `_feed_maker_shadows` tags its shadows. Records nothing."""
        if sig.event_ticker is None or sig.commence_time is None or sig.mid is None:
            return
        ask = market.quote.ask_for(sig.side)
        gates: tuple[str, ...] = ()
        if ask is not None:
            blocked = {
                "net_edge": sig.edge < self._net_edge_threshold(ask),
                "entry_window": sig.event_ticker in entry_window_events,
                "price_floor": ask < self.settings.v2_price_floor,
                "thin_market": reason == "thin_market",
            }
            gates = tuple(f"blocked_{gate}" for gate, hit in blocked.items() if hit) or (
                "taker_pass",
            )
        self._sharp_lane_candidates.append(
            SharpLaneCandidate(
                created_at=now,
                ticker=sig.ticker,
                side=sig.side,
                event_ticker=sig.event_ticker,
                position_key=sig.position_key or "",
                sport=KALSHI_SERIES_TO_SPORT.get(sig.event_ticker.split("-", 1)[0], ""),
                fair=sig.fair_prob,
                mid=sig.mid,
                bid=market.quote.bid_for(sig.side),
                ask=ask,
                commence_time=sig.commence_time,
                fee_type=fees[0],
                fee_multiplier=fees[1],
                gates=gates,
                near_miss_reason=reason,
                measure_only=sig.event_ticker in self._measure_only_events
                or "measure_only" in (sig.tags or ()),
                signal=sig,
            )
        )

    def _v3_maker_price(
        self,
        market: Market,
        side: OutcomeSide,
        fair: Decimal,
        fee_type: str,
        fee_multiplier: Decimal,
    ) -> Decimal | None:
        bid = market.quote.bid_for(side)
        ask = market.quote.ask_for(side)
        if bid is None or ask is None:
            return None
        cent = Decimal("0.01")
        improve = bid + cent

        def fee_at(p: Decimal) -> Decimal:
            return fee_for_ticker(
                market.ticker,
                p,
                Decimal(1),
                "maker",
                schedule=FixedFee(fee_type, fee_multiplier),
                rounding=self.settings.fee_rounding,
            )

        # Orders rest on whole-cent ticks, and the edge must clear the same
        # price-dependent threshold as a taker entry (doubled below 40c in v3).
        price = min(improve, fair - self._net_edge_threshold(improve)).quantize(cent, ROUND_DOWN)
        for _ in range(4):
            if price <= 0:
                return None
            adjusted = min(
                improve,
                fair - fee_at(price) - self._net_edge_threshold(price),
            ).quantize(cent, ROUND_DOWN)
            if adjusted == price:
                break
            price = adjusted
        if price <= 0 or price >= ask:
            return None
        if fair - fee_at(price) - price < self._net_edge_threshold(price):
            return None
        return price

    def _size_v2_signal(
        self,
        signal: Signal,
        *,
        reserved_position: dict[str, Decimal],
        reserved_event: dict[str, Decimal],
        reserved_day: Decimal,
        reserved_total: Decimal,
        reserved_cash: Decimal,
    ) -> Signal | None:
        if self.ledger is None or signal.position_key is None or signal.event_ticker is None:
            self._block("size_zero", signal.event_ticker or "", signal.ticker, "ledger unavailable")
            return None
        open_cost = sum((position.cost for position in self.ledger.positions()), Decimal(0))
        bankroll = self.ledger.cash + open_cost
        maker_first = (
            self.rules_version == "v3"
            and self.settings.v3_execution == "maker_first"
            and signal.maker_price is not None
        )
        if maker_first:
            assert signal.maker_price is not None
            size_price = signal.maker_price
        else:
            size_price = signal.limit_price
        schedule = self._signal_fee(signal)
        if maker_first:
            effective_fee = fee_for_ticker(
                signal.ticker,
                size_price,
                Decimal(1),
                "maker",
                schedule=schedule,
                rounding=self.settings.fee_rounding,
            )
            effective_price = size_price + effective_fee
        else:
            effective_price = size_price + fee_for_ticker(
                signal.ticker, size_price, Decimal(1), "taker", schedule=schedule, rounding=None
            )
        if bankroll <= 0 or effective_price >= 1:
            self._block(
                "size_zero", signal.event_ticker, signal.ticker, "invalid bankroll or price"
            )
            return None
        stake = self._stake(signal.fair_prob - effective_price, effective_price, bankroll)
        utc_day = (
            self.clock().astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        )
        position_fraction = self.settings.v2_position_bankroll_fraction
        include_v3 = self.rules_version == "v3"
        tags = signal.tags or ()
        if "exp_road_dog" in tags and "value" not in tags:
            position_fraction = self.settings.exp_road_dog_position_bankroll_fraction
        position_room = (
            bankroll * position_fraction
            - self.ledger.position_cost(signal.position_key, include_v3=include_v3)
            - reserved_position.get(signal.position_key, Decimal(0))
        )
        event_room = (
            bankroll * self.settings.v2_event_bankroll_fraction
            - self.ledger.event_cost(signal.event_ticker, include_v3=include_v3)
            - reserved_event.get(signal.event_ticker, Decimal(0))
        )
        day_room = (
            bankroll * self.settings.v2_daily_bankroll_fraction
            - self.ledger.v2_new_risk_since(utc_day, include_v3=include_v3)
            - reserved_day
        )
        total_room = (
            bankroll * self.settings.v2_total_open_bankroll_fraction
            - self.ledger.v2_total_open_cost(include_v3=include_v3)
            - reserved_total
        )
        cash_room = self.ledger.available_cash(include_v3=include_v3) - reserved_cash
        budget = min(stake, position_room, event_room, day_room, total_room, cash_room)
        desired = max(
            Decimal(0),
            (budget / effective_price).to_integral_value(rounding=ROUND_DOWN),
        )
        depth = signal.available_size or Decimal(0)
        size = min(desired, depth.to_integral_value(rounding=ROUND_DOWN))
        if size < desired:
            self._block(
                "depth_limited",
                signal.event_ticker or "",
                signal.ticker,
                f"{desired} contracts reduced to displayed depth {size}",
            )
        while size > 0:
            fee = fee_for_ticker(
                signal.ticker,
                size_price,
                size,
                "maker" if maker_first else "taker",
                schedule=schedule,
                rounding=self.settings.fee_rounding,
            )
            cost = size_price * size + fee
            if cost <= budget:
                break
            size -= 1
        if self.rules_version == "v3" and "large_gap" in (signal.tags or ()):
            size = (size / 2).to_integral_value(rounding=ROUND_DOWN)
        if size <= 0:
            self._block("size_zero", signal.event_ticker, signal.ticker, str(budget))
            return None
        return replace(signal, size=size)

    def _refetch_game(self, sport: str, event_id: str) -> ConsensusOdds | None:
        if self.odds is None:
            return None
        try:
            events = self.odds.h2h(sport, self.settings.odds_bookmakers, bypass_cache=True)
        except Exception:
            log.exception("sportsbook_v2: odds refetch failed for %s", sport)
            return None
        return next(
            (
                fresh
                for event in events
                if str(event.get("id")) == event_id
                and (fresh := consensus(event, self.settings.odds_bookmakers)) is not None
            ),
            None,
        )

    def _review_big_edge(
        self,
        market: Market,
        side: OutcomeSide,
        yes_fair: Decimal,
        event_ticker: str,
        sport: str,
        game: ConsensusOdds,
        outcome_name: str,
        now: datetime,
        position_key: str | None = None,
    ) -> tuple[Market, Decimal] | None:
        price = market.quote.ask_for(side)
        side_fair = yes_fair if side is OutcomeSide.yes else Decimal(1) - yes_fair
        if price is None or side_fair - price < self.settings.max_gross_edge:
            return market, yes_fair
        # 7¢ includes UCLAORE's 8.2¢ and SFSEA's 7.5¢ gross edges, both below 10¢.
        whitelisted = market.ticker in self.settings.big_edge_whitelist
        refreshed_market = None
        try:
            if self.kalshi is not None:
                refreshed_market = self.kalshi.get_market(market.ticker)
        except Exception:
            log.exception("sportsbook_v2: Kalshi refetch failed for %s", market.ticker)
        refreshed_game = self._refetch_game(sport, game.event_id) if whitelisted else None
        refreshed_fair = None
        if refreshed_game is not None:
            refreshed_yes_fair = (
                refreshed_game.probs.get("Draw")
                if outcome_name == "Draw"
                else refreshed_game.probs.get(outcome_name)
            )
            self._cache.setdefault(sport, [])
            self._cache[sport] = [
                entry for entry in self._cache[sport] if entry.event_id != refreshed_game.event_id
            ] + [refreshed_game]
            refreshed_fair = (
                refreshed_yes_fair
                if side is OutcomeSide.yes
                else Decimal(1) - refreshed_yes_fair
                if refreshed_yes_fair is not None
                else None
            )
        else:
            refreshed_fair = None
        refreshed_price = (
            refreshed_market.quote.ask_for(side) if refreshed_market is not None else None
        )
        confirmed = (
            whitelisted
            and refreshed_price is not None
            and refreshed_fair is not None
            and refreshed_fair - refreshed_price >= self.settings.max_gross_edge
        )
        self._reviews.append(
            EdgeReview(
                ticker=market.ticker,
                side=side,
                fair_prob=side_fair,
                price=price,
                gross_edge=side_fair - price,
                refetched_price=refreshed_price,
                refetched_fair=refreshed_fair,
                confirmed=confirmed,
                whitelisted=whitelisted,
                created_at=now,
                position_key=position_key,
            )
        )
        if not confirmed:
            self._block(
                "big_edge",
                event_ticker,
                market.ticker,
                "gross edge requires an explicit whitelist and confirming refetches",
                position_key,
            )
            return None
        assert refreshed_market is not None and refreshed_fair is not None
        capped_side_fair = min(side_fair, refreshed_fair)
        yes_fair = capped_side_fair if side is OutcomeSide.yes else Decimal(1) - capped_side_fair
        return refreshed_market, yes_fair

    def _review_large_gap_v3(
        self,
        market: Market,
        side: OutcomeSide,
        yes_fair: Decimal,
        evaluated_yes_fair: Decimal,
        event_ticker: str,
        position_key: str,
        sharp_dispersion: Decimal,
        sharp_book_count: int,
        now: datetime,
    ) -> tuple[Market, Decimal] | None:
        price = market.quote.ask_for(side)
        side_fair = (
            evaluated_yes_fair if side is OutcomeSide.yes else Decimal(1) - evaluated_yes_fair
        )
        if price is None or side_fair - price <= self.settings.max_gross_edge:
            return market, yes_fair

        reason = ""
        refreshed_market: Market | None = None
        refreshed_price: Decimal | None = None
        if side_fair - price > self.settings.v3_large_gap_max:
            reason = f"gross edge exceeds v3_large_gap_max={self.settings.v3_large_gap_max}"
        elif self.settings.v3_large_gap_mode == "block":
            reason = "v3_large_gap_mode=block"
        elif self.ledger is None or not self.ledger.has_recent_large_gap_record(position_key, now):
            reason = "no same-position big_edge/large_gap record from 2-36 hours earlier"
        elif self.kalshi is None:
            reason = "fresh Kalshi orderbook refetch unavailable"
        else:
            try:
                refreshed_quote = self.kalshi.get_orderbook(market.ticker)
                refreshed_price = refreshed_quote.ask_for(side)
                if refreshed_price is not None:
                    refreshed_market = replace(market, quote=refreshed_quote)
            except Exception:
                log.exception(
                    "sportsbook_v3: Kalshi orderbook refetch failed for %s", market.ticker
                )
                reason = "fresh Kalshi orderbook refetch failed"
        if not reason:
            if refreshed_price is None:
                reason = "fresh Kalshi orderbook has no ask"
            elif side_fair - refreshed_price <= self.settings.max_gross_edge:
                reason = "refreshed gross edge is not above max_gross_edge"
        if not reason and sharp_book_count < 2:
            reason = "fewer than two sharp books are available"
        if not reason and sharp_dispersion >= Decimal("0.02"):
            reason = f"sharp-book dispersion is not under 0.02: {sharp_dispersion}"

        confirmed = not reason
        self._reviews.append(
            EdgeReview(
                ticker=market.ticker,
                side=side,
                fair_prob=side_fair,
                price=price,
                gross_edge=side_fair - price,
                refetched_price=refreshed_price,
                refetched_fair=side_fair if refreshed_price is not None else None,
                confirmed=confirmed,
                whitelisted=False,
                created_at=now,
                position_key=position_key,
            )
        )
        if not confirmed:
            self._block("big_edge", event_ticker, market.ticker, reason, position_key)
            return None
        assert refreshed_market is not None
        return refreshed_market, yes_fair

    def evaluate(self, markets: Sequence[Market]) -> list[Signal]:
        self._cache.clear()
        self._fetched_feeds.clear()
        self._blocks.clear()
        self._maker_shadows.clear()
        self._sharp_lane_candidates.clear()
        self._sharp_lane_events.clear()
        self._event_fees.clear()
        self._road_dog_decisions.clear()
        self._devig_power_only_decisions.clear()
        self._shadow_updates.clear()
        self._entry_window_decisions.clear()
        self._single_sharp_decisions.clear()
        self._entry_window_event_tickers.clear()
        self._near_miss_decisions.clear()
        self._line_move_decisions.clear()
        self._feed_pull_candidates.clear()
        self._event_links.clear()
        self._sizing_cohort = None
        self._measure_only_events.clear()
        self._sharp_follow_keys.clear()
        self._sharp_follow_decisions.clear()
        self._sharp_orderbook_calls = 0
        self._quotes = [
            QuoteSnapshot(
                ticker=m.ticker,
                event_ticker=m.event_ticker,
                yes_bid=m.quote.yes_bid,
                yes_ask=m.quote.yes_ask,
                last_price=m.last_price,
                volume=m.volume,
                open_interest=m.open_interest,
                created_at=self.clock(),
            )
            for m in markets
            if KALSHI_SERIES_TO_SPORT.get(m.event_ticker.split("-", 1)[0])
            not in (None, "mma_mixed_martial_arts")
        ]
        self._reviews.clear()
        by_event: dict[str, list[Market]] = defaultdict(list)
        for market in markets:
            by_event[market.event_ticker].append(market)
        now = _parse_time(self.clock()) or datetime.now(timezone.utc)
        for market in markets:
            for side in (OutcomeSide.yes, OutcomeSide.no):
                self._set_shadow_update(market, side, now)
        candidates: dict[str, list[Signal]] = defaultdict(list)
        entry_window_events = self._entry_window_event_tickers
        events_evaluated = 0
        for event_ticker, legs in by_event.items():
            series = event_ticker.split("-", 1)[0]
            settlement_rule = None
            if self.rules_version == "v3":
                settlement_rule = SETTLEMENT_RULES.get(series)
                if settlement_rule is None:
                    self._block("settlement_rule_unknown", event_ticker, legs[0].ticker, series)
                    continue
            sport = KALSHI_SERIES_TO_SPORT.get(series)
            if sport is None or sport == "mma_mixed_martial_arts":
                self._block("unsupported_series", event_ticker, legs[0].ticker, series)
                continue
            events_evaluated += 1
            if settlement_rule is not None:
                rule_mismatch = False
                for market in legs:
                    raw_rules = market.raw.get("rules_primary")
                    rules_primary = raw_rules if isinstance(raw_rules, str) else ""
                    normalized_rules = normalize_rules_text(rules_primary)
                    missing = next(
                        (
                            phrase
                            for phrase in settlement_rule.required_phrases
                            if normalize_rules_text(phrase) not in normalized_rules
                        ),
                        None,
                    )
                    if missing is not None:
                        self._block(
                            "settlement_rule_mismatch",
                            event_ticker,
                            market.ticker,
                            f"missing phrase {missing!r}; rules_primary={rules_primary[:120]}",
                        )
                        rule_mismatch = True
                        break
                if rule_mismatch:
                    continue
                if settlement_rule.needs_draw and not any(
                    market.ticker.removeprefix(event_ticker + "-").upper() in {"TIE", "DRAW"}
                    or market.subtitle.strip().lower() in DRAW_NAMES
                    for market in legs
                ):
                    self._block(
                        "settlement_rule_mismatch",
                        event_ticker,
                        legs[0].ticker,
                        "Kalshi event is missing a TIE leg",
                    )
                    continue
            ticker_date = _ticker_date(event_ticker)
            if ticker_date is None:
                self._block(
                    "no_odds_match", event_ticker, legs[0].ticker, "unparseable ticker date"
                )
                continue
            ids_by_ticker: dict[str, str] = {}
            names_by_id: dict[str, str] = {}
            mapping_error = False
            for market in legs:
                code = market.ticker.removeprefix(event_ticker + "-")
                is_draw = sport.startswith("soccer_") and (
                    code in {"TIE", "DRAW"} or market.subtitle.strip().lower() in DRAW_NAMES
                )
                if is_draw:
                    ids_by_ticker[market.ticker] = "draw"
                    continue
                team_id = team_for_code(series, code, market.subtitle)
                if team_id is None:
                    self._block("mapping_failed", event_ticker, market.ticker, code)
                    mapping_error = True
                    break
                if not kalshi_name_ok(series, team_id, market.subtitle):
                    self._block("title_mismatch", event_ticker, market.ticker, market.subtitle)
                    mapping_error = True
                    break
                ids_by_ticker[market.ticker] = team_id
                names_by_id[team_id] = market.subtitle
            if mapping_error:
                continue
            team_ids = {team_id for team_id in ids_by_ticker.values() if team_id != "draw"}
            if len(team_ids) != 2:
                self._block("mapping_failed", event_ticker, legs[0].ticker, "expected two teams")
                continue
            games = self._match_games(sport, team_ids, ticker_date)
            if not games:
                self._block("no_odds_match", event_ticker, legs[0].ticker)
                continue
            if len(games) > 1 and series == "KXMLBGAME":
                ticker_start = _ticker_start_et(event_ticker)
                if ticker_start is not None:
                    games = [
                        game
                        for game in games
                        if (game_start := _parse_time(game.commence_time)) is not None
                        and abs(game_start.astimezone(ET) - ticker_start) <= timedelta(minutes=60)
                    ]
            if len(games) > 1:
                self._block("ambiguous_match", event_ticker, legs[0].ticker)
                continue
            if not games:
                self._block("ambiguous_match", event_ticker, legs[0].ticker)
                continue
            game = games[0]
            self._event_links[game.event_id] = event_ticker
            if (
                settlement_rule is not None
                and settlement_rule.needs_draw
                and not any(name.strip().casefold() in DRAW_NAMES for name in game.probs)
            ):
                self._block(
                    "settlement_rule_mismatch",
                    event_ticker,
                    legs[0].ticker,
                    "Odds consensus is missing a Draw probability",
                )
                continue
            for odds_name in (game.home_team, game.away_team):
                mapped_id = team_for_odds_name(sport, odds_name)
                if mapped_id is not None:
                    names_by_id[mapped_id] = odds_name
            commence = _parse_time(game.commence_time)
            if commence is None:
                self._block("no_odds_match", event_ticker, legs[0].ticker, "missing commence time")
                continue
            probs_by_id = {
                team_id: game.probs.get(names_by_id[team_id], Decimal(-1)) for team_id in team_ids
            }
            if "draw" in ids_by_ticker.values():
                probs_by_id["draw"] = game.probs.get("Draw", Decimal(-1))
            total = sum(
                (probs_by_id.get(ids_by_ticker[m.ticker], Decimal(-1)) for m in legs),
                Decimal(0),
            )
            if total < Decimal("0.98") or total > Decimal("1.02"):
                self._block("mapping_sum", event_ticker, legs[0].ticker, str(total))
                continue
            # A measure-only feed never trades, so a league disabled for trading still
            # gets its shadow rows.
            if sport in self.settings.v2_disabled_sports and sport not in self.measure_only_feeds:
                self._block("league_disabled", event_ticker, legs[0].ticker, sport)
                continue
            gate_reasons: list[tuple[str, str]] = []
            mismatch = self._start_mismatch(event_ticker, legs, commence)
            if mismatch:
                gate_reasons.append(("start_mismatch", mismatch))
            buffer = self.settings.kickoff_buffer_minutes.get(
                sport, self.settings.kickoff_buffer_default_minutes
            )
            if now >= commence - timedelta(minutes=buffer):
                gate_reasons.append(("kickoff_guard", f"commence={commence.isoformat()}"))
            gate_reasons.extend(self._in_play_reasons(event_ticker, game, commence, legs, now))
            if self.settings.min_lead_hours > 0 and commence - now < timedelta(
                hours=self.settings.min_lead_hours
            ):
                gate_reasons.append(("entry_window", f"commence={commence.isoformat()}"))
            elif self.settings.entry_window_max_hours > 0 and commence - now > timedelta(
                hours=self.settings.entry_window_max_hours
            ):
                gate_reasons.append(
                    (
                        "entry_window",
                        f"commence={commence.isoformat()} beyond "
                        f"{self.settings.entry_window_max_hours}h",
                    )
                )
            if sport in self.measure_only_feeds:
                self._measure_only_events.add(event_ticker)
                if not any(reason == "entry_window" for reason, _ in gate_reasons):
                    gate_reasons.append(("entry_window", f"measure_only feed {sport}"))
            if gate_reasons:
                for reason, detail in gate_reasons:
                    self._block(reason, event_ticker, legs[0].ticker, detail)
                if any(reason != "entry_window" for reason, _ in gate_reasons):
                    continue
                entry_window_events.add(event_ticker)
            self._record_line_move(
                event_ticker, game, legs, ids_by_ticker, names_by_id, commence, now
            )
            if self.fee_cache is None:
                self._block("fee_unknown", event_ticker, legs[0].ticker, series)
                continue
            fee_schedule = self.fee_cache.get(series)
            if fee_schedule is None:
                self._block("fee_unknown", event_ticker, legs[0].ticker, series)
                continue
            fee_type, fee_multiplier = fee_schedule
            if fee_type not in {"quadratic", "quadratic_with_maker_fees"}:
                self._block("unknown_fee_type", event_ticker, legs[0].ticker, fee_type)
                continue
            self._event_fees[event_ticker] = (fee_type, fee_multiplier)
            expected_outcomes = set(ids_by_ticker.values())
            book_probabilities = self._book_probabilities(sport, game, expected_outcomes)
            minimum_books = self.settings.min_books_by_sport.get(sport, self.settings.min_books)
            stale_books = False
            if self.rules_version == "v3":
                book_probabilities, stale_books = self._fresh_books(game, book_probabilities, now)
            if len(book_probabilities) < minimum_books:
                reason = "stale_books" if stale_books else "few_books"
                self._block(
                    reason,
                    event_ticker,
                    legs[0].ticker,
                    f"found {len(book_probabilities)}, require {minimum_books}",
                )
                if (
                    self.rules_version == "v3"
                    and self.settings.v3_single_sharp_cohort == "shadow"
                    and (sport == "americanfootball_ncaaf" or sport.startswith("soccer_"))
                ):
                    sharp_book = next(
                        (book for book in ("pinnacle", "circa") if book in book_probabilities),
                        None,
                    )
                    if sharp_book is not None:
                        for market in legs:
                            outcome_id = ids_by_ticker[market.ticker]
                            methods = book_probabilities[sharp_book].get(outcome_id)
                            if not methods:
                                continue
                            for side in (OutcomeSide.yes, OutcomeSide.no):
                                selected_fair = self._select_fair(
                                    {
                                        name: value
                                        if side is OutcomeSide.yes
                                        else Decimal(1) - value
                                        for name, value in methods.items()
                                    }
                                )
                                if selected_fair is None:
                                    continue
                                fair_pre = selected_fair
                                price = market.quote.ask_for(side)
                                bid = market.quote.bid_for(side)
                                ask_depth = market.quote.ask_size_for(side)
                                if price is None or bid is None:
                                    continue
                                sharp_spread = price - bid
                                if (
                                    sharp_spread > Decimal("0.03")
                                    or ask_depth < self.settings.v3_min_ask_depth
                                ):
                                    continue
                                fair = fair_pre
                                net_edge = (
                                    fair
                                    - price
                                    - self._taker_rate(
                                        market.ticker, price, fee_type, fee_multiplier
                                    )
                                )
                                if net_edge < Decimal("0.03"):
                                    continue
                                position_outcome = (
                                    outcome_id
                                    if side is OutcomeSide.yes
                                    else next(
                                        (team_id for team_id in team_ids if team_id != outcome_id),
                                        outcome_id,
                                    )
                                    if "draw" not in ids_by_ticker.values()
                                    else f"not:{outcome_id}"
                                )
                                self._single_sharp_decisions.append(
                                    Signal(
                                        strategy=self.name,
                                        ticker=market.ticker,
                                        side=side,
                                        fair_prob=fair,
                                        limit_price=price,
                                        edge=net_edge,
                                        size=Decimal(1),
                                        created_at=now,
                                        rules_version=self.rules_version,
                                        position_key=f"{event_ticker}:{position_outcome}",
                                        event_ticker=event_ticker,
                                        tags=("single_sharp",),
                                        commence_time=commence,
                                        fee_type=fee_type,
                                        fee_multiplier=fee_multiplier,
                                        fair_pre_haircut=fair_pre,
                                        available_size=ask_depth,
                                        spread=sharp_spread,
                                        reference_source=sharp_book,
                                        book_count=1,
                                    )
                                )
                continue
            if self.rules_version == "v3":
                self._detect_sharp_moves(
                    sport=sport,
                    event_ticker=event_ticker,
                    game=game,
                    legs=legs,
                    ids_by_ticker=ids_by_ticker,
                    team_ids=team_ids,
                    fee_type=fee_type,
                    fee_multiplier=fee_multiplier,
                    commence=commence,
                    now=now,
                )
            ids = set(team_ids)
            for market in legs:
                outcome_id = ids_by_ticker[market.ticker]
                for side in (OutcomeSide.yes, OutcomeSide.no):
                    outcome_name = "Draw" if outcome_id == "draw" else names_by_id[outcome_id]
                    position_outcome = (
                        outcome_id
                        if side is OutcomeSide.yes
                        else next((team_id for team_id in ids if team_id != outcome_id), outcome_id)
                        if "draw" not in ids_by_ticker.values()
                        else f"not:{outcome_id}"
                    )
                    position_key = f"{event_ticker}:{position_outcome}"
                    ask_depth = market.quote.ask_size_for(side)
                    if self.rules_version == "v3" and (
                        market.open_interest < self.settings.v3_min_open_interest
                        or ask_depth < self.settings.v3_min_ask_depth
                    ):
                        self._record_thin_near_miss(
                            market,
                            side,
                            book_probabilities,
                            outcome_id,
                            sport,
                            fee_type,
                            fee_multiplier,
                            event_ticker,
                            position_key,
                            commence,
                            now,
                        )
                        self._block(
                            "thin_market",
                            event_ticker,
                            market.ticker,
                            f"open_interest={market.open_interest}, ask_depth={ask_depth}, "
                            f"require open_interest >= {self.settings.v3_min_open_interest} "
                            f"and ask_depth >= {self.settings.v3_min_ask_depth}",
                            position_key,
                        )
                        continue
                    if (
                        self.rules_version == "v3"
                        and self.settings.v3_no_reentry
                        and self.ledger is not None
                        and self.ledger.has_v3_position_activity(position_key, now)
                    ):
                        self._block(
                            "already_held",
                            event_ticker,
                            market.ticker,
                            position_key,
                            position_key,
                        )
                        continue
                    reference = self._reference_for_side(
                        book_probabilities, outcome_id, side, sport
                    )
                    if reference is None:
                        self._block("few_books", event_ticker, market.ticker, outcome_name)
                        continue
                    method_fairs, per_book, reference_source, book_spread = reference
                    if book_spread > self.settings.max_book_spread:
                        self._block(
                            "dispersion",
                            event_ticker,
                            market.ticker,
                            str(book_spread),
                        )
                        continue
                    selected_fair = self._select_fair(method_fairs)
                    if selected_fair is None:
                        self._block("few_books", event_ticker, market.ticker, "devig method")
                        continue
                    fair_pre = selected_fair
                    hours_until_start = Decimal(str((commence - now).total_seconds() / 3600))
                    fair = self._fair_after_haircut(fair_pre, hours_until_start)
                    self._set_shadow_update(market, side, now, fair)
                    price = market.quote.ask_for(side)
                    if price is None:
                        self._block("missing_quote", event_ticker, market.ticker, side.value)
                        continue
                    gross_edge = fair - price
                    net_edge = gross_edge - self._taker_rate(
                        market.ticker, price, fee_type, fee_multiplier
                    )
                    threshold = self._net_edge_threshold(price)
                    if price < self.settings.v2_price_floor:
                        self._record_near_miss(
                            ticker=market.ticker,
                            side=side,
                            fair=fair,
                            price=price,
                            net_edge=net_edge,
                            event_ticker=event_ticker,
                            position_key=position_key,
                            commence=commence,
                            now=now,
                            reason="price_floor",
                            devig_json=_devig_json(method_fairs),
                            mid=market.quote.mid_for(side),
                            ask_depth=ask_depth,
                            open_interest=market.open_interest,
                        )
                        self._block("price_floor", event_ticker, market.ticker, str(price))
                        continue
                    if price > self.settings.v2_price_ceiling:
                        self._block("price_ceiling", event_ticker, market.ticker, str(price))
                        continue
                    road_dog_candidate = self._road_dog_candidate(
                        sport, event_ticker, game, commence, outcome_id, side, price, net_edge, now
                    )
                    maker_price = (
                        self._v3_maker_price(market, side, fair, fee_type, fee_multiplier)
                        if self.rules_version == "v3"
                        and self.settings.v3_execution == "maker_first"
                        else None
                    )
                    maker_candidate = maker_price is not None
                    if net_edge < threshold:
                        side_mid = market.quote.mid_for(side)
                        if road_dog_candidate and self.settings.exp_road_dog_mode == "shadow":
                            self._record_side_shadow(
                                self._road_dog_decisions,
                                reason_tag="road_dog",
                                ticker=market.ticker,
                                side=side,
                                fair=fair,
                                price=price,
                                net_edge=net_edge,
                                event_ticker=event_ticker,
                                position_key=position_key,
                                commence=commence,
                                now=now,
                                mid=side_mid,
                                devig_json=_devig_json(method_fairs),
                            )
                        power = method_fairs.get("power")
                        if (
                            self.rules_version == "v3"
                            and self.settings.v3_devig_method == "conservative"
                            and power is not None
                        ):
                            power_fair = self._fair_after_haircut(power, hours_until_start)
                            # Same price, same taker fee: only the fair differs.
                            power_edge = net_edge + (power_fair - fair)
                            if power_edge >= threshold:
                                self._record_side_shadow(
                                    self._devig_power_only_decisions,
                                    reason_tag="devig_power_only",
                                    ticker=market.ticker,
                                    side=side,
                                    fair=power_fair,
                                    price=price,
                                    net_edge=power_edge,
                                    event_ticker=event_ticker,
                                    position_key=position_key,
                                    commence=commence,
                                    now=now,
                                    mid=side_mid,
                                    devig_json=_devig_json(method_fairs),
                                )
                    if (
                        net_edge < threshold
                        and not self._road_dog_trades(road_dog_candidate)
                        and not maker_candidate
                    ):
                        self._record_near_miss(
                            ticker=market.ticker,
                            side=side,
                            fair=fair,
                            price=price,
                            net_edge=net_edge,
                            event_ticker=event_ticker,
                            position_key=position_key,
                            commence=commence,
                            now=now,
                            tags=self._threshold_tags(price),
                            devig_json=_devig_json(method_fairs),
                            mid=market.quote.mid_for(side),
                            ask_depth=ask_depth,
                            open_interest=market.open_interest,
                        )
                        self._block(
                            "net_edge",
                            event_ticker,
                            market.ticker,
                            f"net_edge={net_edge} threshold={threshold}",
                        )
                        continue
                    if price < self.settings.v2_longshot_price and gross_edge < (
                        self.settings.v2_longshot_min_gross
                    ):
                        self._block("longshot_edge", event_ticker, market.ticker, str(gross_edge))
                        continue
                    yes_fair = fair_pre if side is OutcomeSide.yes else Decimal(1) - fair_pre
                    active = (
                        self._review_large_gap_v3(
                            market,
                            side,
                            yes_fair,
                            fair if side is OutcomeSide.yes else Decimal(1) - fair,
                            event_ticker,
                            position_key,
                            book_spread,
                            sum(book in SHARP_BOOKS for book in per_book),
                            now,
                        )
                        if self.rules_version == "v3"
                        else self._review_big_edge(
                            market,
                            side,
                            yes_fair,
                            event_ticker,
                            sport,
                            game,
                            outcome_name,
                            now,
                            position_key,
                        )
                    )
                    if active is None:
                        continue
                    active_market, active_yes_fair = active
                    if active_yes_fair != yes_fair or (
                        self.rules_version == "v3" and active_market is not market
                    ):
                        fair_pre = (
                            active_yes_fair
                            if side is OutcomeSide.yes
                            else Decimal(1) - active_yes_fair
                        )
                        fair = self._fair_after_haircut(fair_pre, hours_until_start)
                        price = active_market.quote.ask_for(side)
                        if price is None:
                            self._block("missing_quote", event_ticker, market.ticker, side.value)
                            continue
                        gross_edge = fair - price
                        net_edge = gross_edge - self._taker_rate(
                            market.ticker, price, fee_type, fee_multiplier
                        )
                        threshold = self._net_edge_threshold(price)
                        if price < self.settings.v2_price_floor:
                            self._record_near_miss(
                                ticker=active_market.ticker,
                                side=side,
                                fair=fair,
                                price=price,
                                net_edge=net_edge,
                                event_ticker=event_ticker,
                                position_key=position_key,
                                commence=commence,
                                now=now,
                                reason="price_floor",
                                devig_json=_devig_json(method_fairs),
                                mid=active_market.quote.mid_for(side),
                                ask_depth=active_market.quote.ask_size_for(side),
                                open_interest=active_market.open_interest,
                            )
                            self._block("price_floor", event_ticker, market.ticker, str(price))
                            continue
                        if price > self.settings.v2_price_ceiling:
                            self._block("price_ceiling", event_ticker, market.ticker, str(price))
                            continue
                        road_dog_candidate = self._road_dog_candidate(
                            sport,
                            event_ticker,
                            game,
                            commence,
                            outcome_id,
                            side,
                            price,
                            net_edge,
                            now,
                        )
                        maker_price = (
                            self._v3_maker_price(
                                active_market, side, fair, fee_type, fee_multiplier
                            )
                            if self.rules_version == "v3"
                            and self.settings.v3_execution == "maker_first"
                            else None
                        )
                        maker_candidate = maker_price is not None
                        if (
                            net_edge < threshold
                            and road_dog_candidate
                            and self.settings.exp_road_dog_mode == "shadow"
                        ):
                            self._record_side_shadow(
                                self._road_dog_decisions,
                                reason_tag="road_dog",
                                ticker=active_market.ticker,
                                side=side,
                                fair=fair,
                                price=price,
                                net_edge=net_edge,
                                event_ticker=event_ticker,
                                position_key=position_key,
                                commence=commence,
                                now=now,
                                mid=active_market.quote.mid_for(side),
                                devig_json=_devig_json(method_fairs),
                            )
                        if (
                            net_edge < threshold
                            and not self._road_dog_trades(road_dog_candidate)
                            and not maker_candidate
                        ):
                            self._record_near_miss(
                                ticker=active_market.ticker,
                                side=side,
                                fair=fair,
                                price=price,
                                net_edge=net_edge,
                                event_ticker=event_ticker,
                                position_key=position_key,
                                commence=commence,
                                now=now,
                                tags=self._threshold_tags(price),
                                devig_json=_devig_json(method_fairs),
                                mid=active_market.quote.mid_for(side),
                                ask_depth=active_market.quote.ask_size_for(side),
                                open_interest=active_market.open_interest,
                            )
                            self._block(
                                "net_edge",
                                event_ticker,
                                market.ticker,
                                f"net_edge={net_edge} threshold={threshold}",
                            )
                            continue
                        if (
                            price < self.settings.v2_longshot_price
                            and gross_edge < self.settings.v2_longshot_min_gross
                        ):
                            self._block(
                                "longshot_edge", event_ticker, market.ticker, str(gross_edge)
                            )
                            continue
                    road_dog_candidate = self._road_dog_candidate(
                        sport, event_ticker, game, commence, outcome_id, side, price, net_edge, now
                    )
                    is_main_candidate = net_edge >= threshold
                    maker_price = (
                        self._v3_maker_price(active_market, side, fair, fee_type, fee_multiplier)
                        if self.rules_version == "v3"
                        and self.settings.v3_execution == "maker_first"
                        else None
                    )
                    maker_candidate = maker_price is not None
                    if (
                        not is_main_candidate
                        and road_dog_candidate
                        and self.settings.exp_road_dog_mode == "shadow"
                    ):
                        self._record_side_shadow(
                            self._road_dog_decisions,
                            reason_tag="road_dog",
                            ticker=active_market.ticker,
                            side=side,
                            fair=fair,
                            price=price,
                            net_edge=net_edge,
                            event_ticker=event_ticker,
                            position_key=position_key,
                            commence=commence,
                            now=now,
                            mid=active_market.quote.mid_for(side),
                            devig_json=_devig_json(method_fairs),
                        )
                    if (
                        not is_main_candidate
                        and not self._road_dog_trades(road_dog_candidate)
                        and not maker_candidate
                    ):
                        self._record_near_miss(
                            ticker=active_market.ticker,
                            side=side,
                            fair=fair,
                            price=price,
                            net_edge=net_edge,
                            event_ticker=event_ticker,
                            position_key=position_key,
                            commence=commence,
                            now=now,
                            tags=self._threshold_tags(price),
                            devig_json=_devig_json(method_fairs),
                            mid=active_market.quote.mid_for(side),
                            ask_depth=active_market.quote.ask_size_for(side),
                            open_interest=active_market.open_interest,
                        )
                        self._block(
                            "net_edge",
                            event_ticker,
                            market.ticker,
                            f"net_edge={net_edge} threshold={threshold}",
                        )
                        continue
                    side_bid = active_market.quote.bid_for(side)
                    spread = price - side_bid if side_bid is not None else None
                    large_gap = (
                        self.rules_version == "v3" and fair - price > self.settings.max_gross_edge
                    )
                    signal = Signal(
                        strategy=self.name,
                        ticker=active_market.ticker,
                        side=side,
                        fair_prob=fair,
                        limit_price=price,
                        edge=net_edge,
                        size=Decimal(1),
                        rationale=(
                            f"{outcome_name} {reference_source} reference, "
                            f"{len(per_book)} books, fair {fair:.3f}"
                        ),
                        taker=True,
                        created_at=now,
                        rules_version=self.rules_version,
                        fee_type=fee_type,
                        fee_multiplier=fee_multiplier,
                        fair_pre_haircut=fair_pre,
                        available_size=active_market.quote.ask_size_for(side),
                        spread=spread,
                        devig_json=json.dumps(
                            {name: str(probability) for name, probability in method_fairs.items()},
                            sort_keys=True,
                        ),
                        reference_source=reference_source,
                        book_count=len(per_book),
                        book_spread=book_spread,
                        book_probs_json=json.dumps(
                            {
                                bookmaker: {
                                    "multiplicative_fair": str(values["multiplicative"]),
                                    "minimum_fair": str(min(values.values())),
                                }
                                for bookmaker, values in per_book.items()
                            },
                            sort_keys=True,
                        ),
                        commence_time=commence,
                        maker_price=maker_price if maker_candidate else None,
                        mid=active_market.quote.mid_for(side),
                    )
                    tags = {"value"} if is_main_candidate or maker_candidate else set()
                    if reference_source == "soft_reference":
                        tags.add("soft_reference")
                    if large_gap:
                        tags.add("large_gap")
                    if road_dog_candidate:
                        tags.add("exp_road_dog")
                    if (
                        self.settings.underdog_min_price
                        <= signal.limit_price
                        <= self.settings.underdog_max_price
                    ):
                        tags.add("underdog")
                    signal = replace(
                        signal,
                        position_key=position_key,
                        event_ticker=event_ticker,
                        tags=tuple(sorted(tags)),
                    )
                    candidates[position_key].append(signal)
                    if is_main_candidate and (signal.ticker, side.value) in self._sharp_follow_keys:
                        self._sharp_follow_decisions.append(
                            replace(signal, tags=(*(signal.tags or ()), "sharp_move_follow"))
                        )
        if self.rules_version == "v3" and events_evaluated >= 10:
            # Events, not blocks: one event can block several legs/sides (dispersion is
            # per side), while the denominator counts events.
            quality_blocks = len(
                {
                    block.event_ticker or block.ticker
                    for block in self._blocks
                    if block.reason
                    in {
                        "title_mismatch",
                        "mapping_sum",
                        "mapping_mismatch",
                        "dispersion",
                        "settlement_rule_mismatch",
                    }
                }
            )
            fraction = Decimal(quality_blocks) / Decimal(events_evaluated)
            if fraction > self.settings.v3_dq_stop_fraction:
                self._block(
                    "dq_stop",
                    "",
                    "",
                    f"{quality_blocks}/{events_evaluated} data-quality blocks",
                )
                self._finish_feed_pulls([])
                return []
        out: list[Signal] = []
        # One injury fetch per verified sport per run; ESPN is free.
        injury_client = InjuryClient() if self.settings.injury_gate != "off" else None
        self._injury_skip_logged = set()
        reserved_position: dict[str, Decimal] = {}
        reserved_event: dict[str, Decimal] = {}
        reserved_day = Decimal(0)
        reserved_total = Decimal(0)
        reserved_cash = Decimal(0)
        for position_key, signals in candidates.items():
            selected_shadow = min(
                signals,
                key=lambda sig: (
                    sig.limit_price
                    + fee_for_ticker(
                        sig.ticker,
                        sig.limit_price,
                        Decimal(1),
                        "taker",
                        schedule=self._signal_fee(sig),
                        rounding=None,
                    ),
                    0 if sig.side is OutcomeSide.yes else 1,
                    sig.ticker,
                ),
            )
            trade_candidates = sorted(
                (
                    sig
                    for sig in signals
                    if sig.spread is not None and sig.spread <= self.settings.v2_max_spread
                ),
                key=lambda sig: (
                    sig.limit_price
                    + fee_for_ticker(
                        sig.ticker,
                        sig.limit_price,
                        Decimal(1),
                        "taker",
                        schedule=self._signal_fee(sig),
                        rounding=None,
                    ),
                    0 if sig.side is OutcomeSide.yes else 1,
                    sig.ticker,
                ),
            )
            if not trade_candidates:
                self._block(
                    "wide_spread",
                    selected_shadow.event_ticker or "",
                    selected_shadow.ticker,
                    str(selected_shadow.spread)
                    if selected_shadow.spread is not None
                    else "missing bid",
                )
            else:
                blocked, would_block = self._injury_gate_check(
                    selected_shadow.event_ticker or "",
                    position_key,
                    selected_shadow.ticker,
                    injury_client,
                )
                sized = None
                if not blocked:
                    for candidate in trade_candidates:
                        sized = self._size_v2_signal(
                            candidate,
                            reserved_position=reserved_position,
                            reserved_event=reserved_event,
                            reserved_day=reserved_day,
                            reserved_total=reserved_total,
                            reserved_cash=reserved_cash,
                        )
                        if sized is not None:
                            break
                if sized is not None and would_block:
                    sized = replace(
                        sized,
                        tags=(*(sized.tags or ()), "injury_gate_would_block"),
                    )
                if sized is not None:
                    if sized.event_ticker in entry_window_events:
                        self._entry_window_decisions.append(sized)
                    else:
                        out.append(sized)
                        fee = fee_for_ticker(
                            sized.ticker,
                            sized.limit_price,
                            sized.size,
                            "taker",
                            schedule=self._signal_fee(sized),
                            rounding=self.settings.fee_rounding,
                        )
                        cost = sized.limit_price * sized.size + fee
                        reserved_position[position_key] = (
                            reserved_position.get(position_key, Decimal(0)) + cost
                        )
                        reserved_event[sized.event_ticker or ""] = (
                            reserved_event.get(sized.event_ticker or "", Decimal(0)) + cost
                        )
                        reserved_day += cost
                        reserved_total += cost
                        reserved_cash += cost
            for rejected in signals:
                if rejected is not selected_shadow:
                    event_ticker = rejected.event_ticker or ""
                    self._block(
                        "duplicate_position",
                        event_ticker,
                        rejected.ticker,
                        position_key,
                    )
        self._feed_maker_shadows(markets, candidates, entry_window_events, now)
        self._finish_feed_pulls(out)
        return out
