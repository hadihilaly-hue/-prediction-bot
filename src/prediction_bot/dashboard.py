"""Self-contained HTML dashboard rendered from the paper ledger.

No external assets: data is embedded as JSON and drawn with vanilla JS/SVG so the
page works from GitHub Pages, a file:// URL, or a phone with no build step.
"""

from __future__ import annotations

import html
import json
import random
import statistics
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import cast

from prediction_bot.analysis import Fill, band, monte_carlo, outcome_key
from prediction_bot.clv_report import clv_report
from prediction_bot.config import Settings
from prediction_bot.maker_gate import evaluate_maker_gate
from prediction_bot.odds import KALSHI_SERIES_TO_SPORT
from prediction_bot.paper.ledger import (
    SHARP_LANE_REASON,
    UNDERDOG_LANE_NOCASH_REASON,
    UNDERDOG_LANE_REASON,
    Ledger,
    lane_fill_sql,
    sharp_lane_sql,
)
from prediction_bot.position_clv import weighted_position_clv
from prediction_bot.sharp_lane import lane_halt_reason as sharp_lane_halt_reason
from prediction_bot.teams import team_name_for_code
from prediction_bot.underdog_lane import lane_halt_reason


def _num(d: Decimal | None) -> float | None:
    return None if d is None else float(d)


def _mean_ci95(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 5:
        return None
    mean = statistics.mean(values)
    margin = 1.96 * statistics.stdev(values) / (len(values) ** 0.5)
    return mean - margin, mean + margin


def _measurement_data(ledger: Ledger, settings: Settings | None = None) -> dict[str, object]:
    rows = ledger.conn.execute(
        "SELECT f.id,f.created_at,f.strategy,f.ticker,f.side,f.price,f.count,f.fee,"
        "f.fair_prob,s.result,f.rules_version,f.position_key,f.event_ticker,f.tags,"
        "f.commence_time,f.commence_time_backfill,f.clv_status,f.clv_kalshi,"
        "f.clv_gameday,f.line_move_since_entry,f.clv_exit FROM fills f "
        "LEFT JOIN settlements s ON s.ticker=f.ticker ORDER BY f.id"
    ).fetchall()
    fills: list[tuple[Fill, str, str | None, str | None, str | None, str | None]] = []
    groups: dict[
        tuple[str, tuple[str, str]],
        list[tuple[Fill, str | None, str | None, str | None, str | None, str | None]],
    ] = {}
    exit_clv_by_id = {
        int(row[0]): str(row[20]) for row in rows if row[16] == "ok" and row[20] is not None
    }
    for row in rows:
        ts = datetime.fromisoformat(str(row[1]).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        fill = Fill(
            int(row[0]),
            ts,
            str(row[2]),
            str(row[3]),
            str(row[4]),
            float(row[5]),
            float(row[6]),
            float(row[7]),
            float(row[8]),
            row[9],
        )
        version = str(row[10] or "v1")
        key = outcome_key(fill) if "-" in fill.ticker else (fill.event, f"outcome:{fill.side}")
        clv = None if row[16] != "ok" or row[17] is None else str(row[17])
        gameday = None if row[16] != "ok" or row[18] is None else str(row[18])
        commence_value = row[14] or row[15]
        commence = None if commence_value is None else str(commence_value)
        tags = None if row[13] is None else str(row[13])
        line_move = None if row[16] != "ok" or row[19] is None else str(row[19])
        fills.append((fill, version, clv, gameday, commence, tags))
        groups.setdefault((version, key), []).append(
            (fill, clv, gameday, commence, line_move, tags)
        )

    positions: list[dict[str, object]] = []
    event_titles = ledger.event_titles()
    for (version, key), legs in groups.items():
        count = sum(fill.count for fill, *_ in legs)
        avg_price = sum(fill.price * fill.count for fill, *_ in legs) / count
        avg_fair = sum(fill.fair * fill.count for fill, *_ in legs) / count
        settled = [fill for fill, *_ in legs if fill.won is not None]
        clvs = [(float(clv), fill.count) for fill, clv, *_ in legs if clv is not None]
        day_clvs = [(float(day), fill.count) for fill, _, day, *_ in legs if day is not None]
        line_moves = [
            (float(move), fill.count) for fill, _, _, _, move, _ in legs if move is not None
        ]
        exit_clvs = [
            (float(exit_clv_by_id[fill.id]), fill.count)
            for fill, *_ in legs
            if fill.id in exit_clv_by_id
        ]
        commence = next((row[3] for row in legs if row[3]), None)
        created = min(fill.created_at for fill, *_ in legs)
        window = "unknown"
        if commence:
            start = datetime.fromisoformat(commence.replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            hours = (start - created).total_seconds() / 3600
            window = (
                "72h+"
                if hours >= 72
                else "24-72h"
                if hours >= 24
                else "2-24h"
                if hours >= 2
                else "<2h"
            )
        pos_clv_value = weighted_position_clv(clvs)
        pos_clv = None if pos_clv_value is None else float(pos_clv_value)
        pos_day = (
            sum(value * n for value, n in day_clvs) / sum(n for _, n in day_clvs)
            if day_clvs
            else None
        )
        outcome_name = team_name_for_code(key[0].split("-", 1)[0], key[1])
        game = ledger.game_label(key[0], event_titles)
        if key[1].startswith("not "):
            excluded_name = team_name_for_code(key[0].split("-", 1)[0], key[1][4:])
            summary = (
                f"Any outcome except {excluded_name} in {game}"
                if excluded_name
                else f"{key[1]} in {game}"
            )
        else:
            summary = (
                f"{outcome_name} win in {game}" if outcome_name else f"{key[1]} outcome in {game}"
            )
        strategy_tags = {fill.strategy for fill, *_ in legs}
        strategy_tags.update(
            tag.strip()
            for _, _, _, _, _, tags in legs
            if tags
            for tag in tags.split(",")
            if tag.strip()
        )
        position: dict[str, object] = {
            "version": version,
            "summary": summary,
            "event": key[0],
            "outcome": key[1],
            "contracts": count,
            "price": avg_price,
            "fair": avg_fair,
            "result": "open" if not settled else ("W" if settled[0].won else "L"),
            "pnl": sum(fill.pnl or 0.0 for fill in settled),
            "strategy_tags": ", ".join(sorted(strategy_tags)),
            "clv": pos_clv,
            "clv_gameday": pos_day,
            "clv_exit": (
                sum(value * n for value, n in exit_clvs) / sum(n for _, n in exit_clvs)
                if exit_clvs
                else None
            ),
            "line_move": (
                sum(value * n for value, n in line_moves) / sum(n for _, n in line_moves)
                if line_moves
                else None
            ),
            "league": key[0].split("-", 1)[0],
            "window": window,
            "price_band": band(avg_price),
            "n_fills": len(legs),
        }
        positions.append(position)

    settled_fills = [fill for fill, *_ in fills if fill.won is not None]
    settled_positions = [position for position in positions if position["result"] != "open"]
    brier_fill = (
        sum((f.fair - (1.0 if f.won else 0.0)) ** 2 for f in settled_fills) / len(settled_fills)
        if settled_fills
        else None
    )
    brier_pos = (
        sum(
            (float(cast(float, p["fair"])) - (1.0 if p["result"] == "W" else 0.0)) ** 2
            for p in settled_positions
        )
        / len(settled_positions)
        if settled_positions
        else None
    )
    rng = random.Random(7)

    def brier_interval(items: list[tuple[str, float]]) -> list[float] | None:
        by_event: dict[str, list[float]] = {}
        for event, score in items:
            by_event.setdefault(event, []).append(score)
        keys = list(by_event)
        if not keys:
            return None
        resamples = []
        for _ in range(2000):
            values = [score for _ in keys for score in by_event[rng.choice(keys)]]
            resamples.append(sum(values) / len(values))
        resamples.sort()
        return [resamples[49], resamples[1949]]

    fill_scores = [
        (fill.event, (fill.fair - (1.0 if fill.won else 0.0)) ** 2) for fill in settled_fills
    ]
    fill_market_scores = [
        (fill.event, (fill.price - (1.0 if fill.won else 0.0)) ** 2) for fill in settled_fills
    ]
    position_scores = [
        (
            str(position["event"]),
            (float(cast(float, position["fair"])) - (1.0 if position["result"] == "W" else 0.0))
            ** 2,
        )
        for position in settled_positions
    ]
    position_market_scores = [
        (
            str(position["event"]),
            (float(cast(float, position["price"])) - (1.0 if position["result"] == "W" else 0.0))
            ** 2,
        )
        for position in settled_positions
    ]
    pnl_values = [float(cast(float, p["pnl"])) for p in settled_positions]
    top_three = sum(sorted(pnl_values, reverse=True)[:3])
    clv_groups: dict[str, dict[str, object]] = {}
    for dimension in ("league", "window", "price_band"):
        buckets: dict[str, list[float]] = {}
        for position in positions:
            if position["clv"] is not None:
                buckets.setdefault(str(position[dimension]), []).append(
                    float(cast(float, position["clv"]))
                )
        clv_groups[dimension] = {
            name: {
                "n": len(values),
                "mean": statistics.mean(values),
                "median": statistics.median(values),
                "histogram": {
                    "<-10c": sum(value < -10 for value in values),
                    "-10..-5c": sum(-10 <= value < -5 for value in values),
                    "-5..0c": sum(-5 <= value < 0 for value in values),
                    "0..5c": sum(0 <= value < 5 for value in values),
                    "5..10c": sum(5 <= value < 10 for value in values),
                    "10c+": sum(value >= 10 for value in values),
                },
                "too_few_to_be_evidence": len(values) < 50,
                "evidence_note": "too few to be evidence" if len(values) < 50 else None,
            }
            for name, values in buckets.items()
        }
    calibration: dict[str, dict[str, float]] = {}
    for position in settled_positions:
        lo = int(float(cast(float, position["fair"])) * 10) * 10
        bucket = f"{lo}-{lo + 9}%"
        entry = calibration.setdefault(bucket, {"n": 0, "wins": 0, "expected_wins": 0})
        entry["n"] += 1
        entry["wins"] += int(position["result"] == "W")
        entry["expected_wins"] += float(cast(float, position["fair"]))
    for entry in calibration.values():
        entry["observed_win_rate"] = entry["wins"] / entry["n"]
        entry["predicted_win_rate"] = entry["expected_wins"] / entry["n"]
    # A blocks row stands for seen_count identical blocks on one ticker within one UTC
    # day; blocks_rollup holds the counts of rows the archive moved out of the ledger.
    blocks = ledger.conn.execute(
        "SELECT reason,SUM(n) FROM (SELECT reason,seen_count AS n FROM blocks "
        "UNION ALL SELECT reason,n FROM blocks_rollup) GROUP BY reason ORDER BY SUM(n) DESC"
    ).fetchall()
    # From midnight UTC 7 days ago: a merged row never spans a UTC day, so a day-aligned
    # window counts exactly what one row per block would have.
    recent_cutoff = _blocks_week_start(datetime.now(timezone.utc))
    recent_blocks = []
    for reason, count in blocks:
        recent = ledger.conn.execute(
            "SELECT COALESCE(SUM(seen_count),0) FROM blocks WHERE reason=? AND created_at >= ?",
            (reason, recent_cutoff),
        ).fetchone()[0]
        recent_blocks.append({"reason": reason, "7d": recent, "all": count})
    latest_run = ledger.conn.execute(
        "SELECT odds_used,odds_remaining FROM runs WHERE odds_used IS NOT NULL "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    shadow = ledger.conn.execute(
        "SELECT COALESCE(rules_version,'v1'),window,COUNT(*),SUM(would_trade) "
        "FROM shadow_decisions WHERE would_trade=1 AND reason NOT IN ('single_sharp',?,?,?) "
        "GROUP BY 1,2 ORDER BY 1,2",
        # the lanes' no-cash books have their own tables
        (UNDERDOG_LANE_REASON, UNDERDOG_LANE_NOCASH_REASON, SHARP_LANE_REASON),
    ).fetchall()
    maker = ledger.conn.execute(
        "SELECT status,COUNT(*) FROM maker_shadow GROUP BY status ORDER BY status"
    ).fetchall()
    maker_fills = ledger.conn.execute(
        "SELECT m.side,m.price,m.size,m.maker_fee,m.clv_kalshi,s.result "
        "FROM maker_shadow m LEFT JOIN settlements s ON s.ticker=m.ticker "
        "WHERE m.status='filled'"
    ).fetchall()
    maker_settled = [
        (side, Decimal(price), Decimal(size), Decimal(fee), result)
        for side, price, size, fee, _clv, result in maker_fills
        if result is not None
    ]
    maker_clvs = [float(clv) for _s, _p, _n, _f, clv, _r in maker_fills if clv is not None]
    maker_pnl = sum(
        (size if result == side else Decimal(0)) - price * size - fee
        for side, price, size, fee, result in maker_settled
    )
    maker_metrics = ledger.maker_shadow_metrics()
    settings = settings or Settings()
    gate = evaluate_maker_gate(ledger, settings)
    latest_execution = ledger.latest_execution_mode()

    def maker_metric_float(name: str) -> float | None:
        value = maker_metrics[name]
        return None if value is None else float(value)

    clv_exclusions = {
        version: {"in_game": 0, "no_commence": 0, "pending": 0} for version in ("v1", "v2", "v3")
    }
    for version, status, count in ledger.conn.execute(
        "SELECT COALESCE(rules_version,'v1'),clv_status,COUNT(*) FROM fills "
        "WHERE clv_status IN ('in_game','no_commence','pending') GROUP BY 1,2"
    ):
        clv_exclusions.setdefault(str(version), {"in_game": 0, "no_commence": 0, "pending": 0})[
            str(status)
        ] = int(count)
    quality = {
        "blocks": recent_blocks,
        "edge_reviews": ledger.conn.execute("SELECT COUNT(*) FROM edge_reviews").fetchone()[0],
        "odds_used": None if latest_run is None else latest_run[0],
        "odds_remaining": None if latest_run is None else latest_run[1],
        "maker_shadow": {str(status): count for status, count in maker},
        "maker_shadow_pnl": {
            "n": len(maker_settled),
            "value": float(maker_pnl),
            "unit": "USD",
            "too_few_to_be_evidence": len(maker_settled) < 50,
            "evidence_note": "too few to be evidence" if len(maker_settled) < 50 else None,
        },
        "maker_shadow_clv": {
            "n": len(maker_clvs),
            "mean": statistics.mean(maker_clvs) if maker_clvs else None,
            "median": statistics.median(maker_clvs) if maker_clvs else None,
            "unit": "cents",
            "too_few_to_be_evidence": len(maker_clvs) < 50,
            "evidence_note": "too few to be evidence" if len(maker_clvs) < 50 else None,
        },
        "maker_shadow_scoring": {
            rule: {
                "scored": maker_metrics[f"{rule}_scored"],
                "filled": maker_metrics[f"{rule}_filled"],
                "fill_rate": maker_metric_float(f"{rule}_fill_rate"),
                "settled": maker_metrics[f"{rule}_settled"],
                "pnl": maker_metric_float(f"{rule}_pnl"),
                "clv_count": maker_metrics[f"{rule}_clv_count"],
                "mean_clv": maker_metric_float(f"{rule}_mean_clv"),
                "exit_clv_count": maker_metrics[f"{rule}_exit_clv_count"],
                "mean_exit_clv": maker_metric_float(f"{rule}_mean_exit_clv"),
            }
            for rule in ("trade_through", "optimistic", "queue")
        },
        "depth_limited_all_time": sum(
            int(row["all"]) for row in recent_blocks if "depth" in str(row["reason"])
        ),
        "mapping_failures_all_time": sum(
            int(row["all"]) for row in recent_blocks if "mapping" in str(row["reason"])
        ),
        "shadow_decisions": [
            {"version": v, "window": w, "n": n, "would_trade": traded} for v, w, n, traded in shadow
        ],
        "clv_exclusions": clv_exclusions,
        "maker_gate": {
            "taker_n": gate.taker_n,
            "taker_mean": _num(gate.taker_mean),
            "taker_ci_low": _num(gate.taker_ci_low),
            "taker_ci_high": _num(gate.taker_ci_high),
            "maker_scored": gate.maker_scored,
            "maker_clv_n": gate.maker_clv_n,
            "maker_mean": _num(gate.maker_mean),
            "queue_n": gate.queue_n,
            "queue_mean": _num(gate.queue_mean),
            "queue_ci_low": _num(gate.queue_ci_low),
            "queue_ci_high": _num(gate.queue_ci_high),
            "passed": gate.passed,
            "reason": gate.reason,
            "configured": settings.v3_execution,
            "thresholds": {"min_queue_fills": settings.v3_maker_gate_min_queue_fills},
            "resolved": None if latest_execution is None else latest_execution["resolved"],
            "requested": None if latest_execution is None else latest_execution["requested"],
        },
    }
    quality["entry_window_clv"] = {
        version: {
            window: _entry_window_clv_summary(ledger, version, window)
            for window in ("72h+", "24-72h", "2-24h")
        }
        for version in ("v3", "v2")
    }
    quality["clv_single_sharp"] = _single_sharp_clv_data(ledger)
    clv_cohorts = _clv_cohort_data(ledger)
    quality["clv_by_edge"] = clv_cohorts["clv_by_edge"]
    quality["clv_by_window"] = clv_cohorts["clv_by_window"]
    road_dog_positions = [
        position for position in positions if "exp_road_dog" in str(position["strategy_tags"])
    ]
    road_dog_settled = [position for position in road_dog_positions if position["result"] != "open"]
    road_dog_clv = [
        float(cast(float, position["clv"]))
        for position in road_dog_positions
        if position["clv"] is not None
    ]
    quality["exp_road_dog"] = {
        "positions": len(road_dog_positions),
        "settled": len(road_dog_settled),
        "pnl": sum(float(cast(float, position["pnl"])) for position in road_dog_settled),
        "clv_n": len(road_dog_clv),
        "clv_mean": statistics.mean(road_dog_clv) if road_dog_clv else None,
        "evaluation_note": "Evaluate at 50 and 100 positions; rankings and neutral-site data are absent.",
    }
    quality["underdog_lane"] = _underdog_lane_data(ledger, settings)
    quality["sharp_lane"] = _sharp_lane_data(ledger, settings)
    line_move = ledger.conn.execute(
        "SELECT COUNT(*),SUM(would_trade),"
        "SUM(CASE WHEN clv_status='ok' AND clv_kalshi IS NOT NULL THEN 1 ELSE 0 END),"
        "AVG(CASE WHEN clv_status='ok' THEN CAST(clv_kalshi AS REAL) END) "
        "FROM shadow_decisions WHERE strategy='line_move_follower' AND would_trade=1"
    ).fetchone()
    quality["line_move_follower"] = {
        "observations": int(line_move[0] or 0),
        "would_trade": int(line_move[1] or 0),
        "settled_clv_n": int(line_move[2] or 0),
        "settled_clv_mean": None if line_move[3] is None else float(line_move[3]),
        "note": "No trading until at least 50 observations.",
    }
    monte_carlo_result = None
    if settled_fills:
        p_market, mean_market = monte_carlo(
            settled_fills, "price", sum(f.pnl or 0 for f in settled_fills), 20_000, rng
        )
        p_fair, mean_fair = monte_carlo(
            settled_fills, "fair", sum(f.pnl or 0 for f in settled_fills), 20_000, rng
        )
        monte_carlo_result = {
            "runs": 20_000,
            "market": {"p_ge_realized": p_market, "mean_pnl": mean_market},
            "bot_fair": {"p_ge_realized": p_fair, "mean_pnl": mean_fair},
        }

    by_version: dict[str, dict[str, object]] = {}
    for version in ("v3", "v2", "v1"):
        version_positions = [p for p in positions if p["version"] == version]
        version_fills = [fill for fill, v, *_ in fills if v == version]
        version_settled_fills = [fill for fill in version_fills if fill.won is not None]
        version_settled_positions = [p for p in version_positions if p["result"] != "open"]
        version_fill_scores = [
            (fill.event, (fill.fair - (1.0 if fill.won else 0.0)) ** 2)
            for fill in version_settled_fills
        ]
        version_fill_market_scores = [
            (fill.event, (fill.price - (1.0 if fill.won else 0.0)) ** 2)
            for fill in version_settled_fills
        ]
        version_position_scores = [
            (
                str(position["event"]),
                (float(cast(float, position["fair"])) - (1.0 if position["result"] == "W" else 0.0))
                ** 2,
            )
            for position in version_settled_positions
        ]
        version_position_market_scores = [
            (
                str(position["event"]),
                (
                    float(cast(float, position["price"]))
                    - (1.0 if position["result"] == "W" else 0.0)
                )
                ** 2,
            )
            for position in version_settled_positions
        ]
        version_clv: dict[str, dict[str, object]] = {}
        for dimension in ("league", "window", "price_band"):
            version_buckets: dict[str, list[float]] = {}
            for position in version_positions:
                if position["clv"] is not None:
                    version_buckets.setdefault(str(position[dimension]), []).append(
                        float(cast(float, position["clv"]))
                    )
            version_clv[dimension] = {
                name: {
                    "n": len(values),
                    "mean": statistics.mean(values),
                    "median": statistics.median(values),
                    "histogram": {
                        "<-10c": sum(value < -10 for value in values),
                        "-10..-5c": sum(-10 <= value < -5 for value in values),
                        "-5..0c": sum(-5 <= value < 0 for value in values),
                        "0..5c": sum(0 <= value < 5 for value in values),
                        "5..10c": sum(5 <= value < 10 for value in values),
                        "10c+": sum(value >= 10 for value in values),
                    },
                    "evidence_note": "too few to be evidence" if len(values) < 50 else None,
                }
                for name, values in version_buckets.items()
            }
        version_calibration: dict[str, dict[str, float]] = {}
        for position in version_settled_positions:
            lo = int(float(cast(float, position["fair"])) * 10) * 10
            bucket = f"{lo}-{lo + 9}%"
            entry = version_calibration.setdefault(bucket, {"n": 0, "wins": 0, "expected_wins": 0})
            entry["n"] += 1
            entry["wins"] += int(position["result"] == "W")
            entry["expected_wins"] += float(cast(float, position["fair"]))
        for entry in version_calibration.values():
            entry["observed_win_rate"] = entry["wins"] / entry["n"]
            entry["predicted_win_rate"] = entry["expected_wins"] / entry["n"]
        version_monte_carlo = None
        if version_settled_fills:
            realized = sum(fill.pnl or 0 for fill in version_settled_fills)
            p_market, mean_market = monte_carlo(
                version_settled_fills, "price", realized, 20_000, rng
            )
            p_fair, mean_fair = monte_carlo(version_settled_fills, "fair", realized, 20_000, rng)
            version_monte_carlo = {
                "runs": 20_000,
                "market": {"p_ge_realized": p_market, "mean_pnl": mean_market},
                "bot_fair": {"p_ge_realized": p_fair, "mean_pnl": mean_fair},
            }
        version_pnls = [float(cast(float, p["pnl"])) for p in version_settled_positions]
        version_top_three = sum(sorted(version_pnls, reverse=True)[:3])
        by_version[version] = {
            "top_three_pnl": version_top_three,
            "other_pnl": sum(version_pnls) - version_top_three,
            "clv": version_clv,
            "calibration": version_calibration,
            "brier_fills": {
                "n": len(version_settled_fills),
                "value": (
                    sum(score for _, score in version_fill_scores) / len(version_fill_scores)
                    if version_fill_scores
                    else None
                ),
                "ci95": brier_interval(version_fill_scores),
                "market_value": (
                    sum(score for _, score in version_fill_market_scores)
                    / len(version_fill_market_scores)
                    if version_fill_market_scores
                    else None
                ),
                "market_ci95": brier_interval(version_fill_market_scores),
            },
            "brier_positions": {
                "n": len(version_settled_positions),
                "value": (
                    sum(score for _, score in version_position_scores)
                    / len(version_position_scores)
                    if version_position_scores
                    else None
                ),
                "ci95": brier_interval(version_position_scores),
                "market_value": (
                    sum(score for _, score in version_position_market_scores)
                    / len(version_position_market_scores)
                    if version_position_market_scores
                    else None
                ),
                "market_ci95": brier_interval(version_position_market_scores),
            },
            "monte_carlo": version_monte_carlo,
        }
    return {
        "positions": positions,
        "top_three_pnl": top_three,
        "other_pnl": sum(pnl_values) - top_three,
        "clv": clv_groups,
        "calibration": calibration,
        "brier_fills": {
            "n": len(settled_fills),
            "value": brier_fill,
            "ci95": brier_interval(fill_scores),
            "market_value": (
                sum(score for _, score in fill_market_scores) / len(fill_market_scores)
                if fill_market_scores
                else None
            ),
            "market_ci95": brier_interval(fill_market_scores),
        },
        "brier_positions": {
            "n": len(settled_positions),
            "value": brier_pos,
            "ci95": brier_interval(position_scores),
            "market_value": (
                sum(score for _, score in position_market_scores) / len(position_market_scores)
                if position_market_scores
                else None
            ),
            "market_ci95": brier_interval(position_market_scores),
        },
        "monte_carlo": monte_carlo_result,
        "quality": quality,
        "by_version": by_version,
    }


def _underdog_lane_data(ledger: Ledger, settings: Settings | None = None) -> dict[str, object]:
    """The underdog lane's two books, built from the same picks.

    `lane` is the cash book: fills of resting orders the market traded through, plus picks
    bought at the ask. `instant` is the first pick of each game booked as if it had filled
    at its price at once (v1's paper fill rule); it never moved cash.
    """

    def book(
        rows: list[tuple[str, Decimal, Decimal, Decimal, str | None, float | None, str | None]],
    ) -> dict[str, object]:
        settled = [row for row in rows if row[4] in ("yes", "no")]
        pnl = sum(
            (
                (size if side == result else Decimal(0)) - price * size - fee
                for side, price, size, fee, result, _clv, _status in settled
            ),
            Decimal(0),
        )
        clvs = [clv for *_rest, clv, status in rows if status == "ok" and clv is not None]
        return {
            "bets": len(rows),
            "open": len(rows) - len(settled),
            "settled": len(settled),
            "wins": sum(1 for row in settled if row[0] == row[4]),
            "pnl": float(pnl),
            "staked": float(sum((row[1] * row[2] + row[3] for row in settled), Decimal(0))),
            "clv_n": len(clvs),
            "clv_mean": statistics.mean(clvs) if clvs else None,
        }

    fills = [
        (str(side), Decimal(price), Decimal(count), Decimal(fee), result, clv, status)
        for side, price, count, fee, result, clv, status in ledger.conn.execute(
            "SELECT f.side,f.price,f.count,f.fee,s.result,CAST(f.clv_kalshi AS REAL),"
            "f.clv_status FROM fills f LEFT JOIN settlements s ON s.ticker=f.ticker "
            f"WHERE {lane_fill_sql('f')} ORDER BY f.id"
        )
    ]
    instant = []
    for side, price, size, fair, net_edge, result, clv, status in ledger.conn.execute(
        "SELECT d.side,d.price,d.size,d.fair,d.net_edge,s.result,CAST(d.clv_kalshi AS REAL),"
        "d.clv_status FROM shadow_decisions d LEFT JOIN settlements s ON s.ticker=d.ticker "
        "WHERE d.reason=? ORDER BY d.id",
        (UNDERDOG_LANE_REASON,),
    ):
        contracts = Decimal(size)
        fee = Decimal(0)
        if net_edge is not None:
            # net_edge was stored as fair - price - fee per contract.
            fee = ((Decimal(fair) - Decimal(price) - Decimal(net_edge)) * contracts).quantize(
                Decimal("0.0001")
            )
        instant.append((str(side), Decimal(price), contracts, fee, result, clv, status))
    # Shadow mode: fills of no-cash orders and picks at the ask, never in `fills`.
    nocash = _no_cash_book(ledger, UNDERDOG_LANE_NOCASH_REASON)
    fills += nocash
    orders = {
        str(status): int(count)
        for status, count in ledger.conn.execute(
            f"SELECT status,COUNT(*) FROM paper_orders WHERE {lane_fill_sql()} GROUP BY status"
        )
    }
    at_ask = sum(
        1
        for (tags,) in ledger.conn.execute(f"SELECT f.tags FROM fills f WHERE {lane_fill_sql('f')}")
        if "taker" in str(tags).split(",")
    ) + sum(
        1
        for (tags,) in ledger.conn.execute(
            "SELECT tags FROM shadow_decisions WHERE reason=?", (UNDERDOG_LANE_NOCASH_REASON,)
        )
        if "taker" in str(tags).split(",")
    )
    halted = None
    if settings is not None and settings.underdog_lane in ("paper", "shadow"):
        halted = lane_halt_reason(settings, ledger, datetime.now(timezone.utc))
    return {
        "mode": None if settings is None else settings.underdog_lane,
        "halted": halted,
        "lane": book(fills),
        "instant": book(instant),
        "orders": orders,
        "bought_at_ask": at_ask,
        "no_cash_bets": len(nocash),
    }


_BookRow = tuple[str, Decimal, Decimal, Decimal, str | None, float | None, str | None]


def _no_cash_book(ledger: Ledger, reason: str) -> list[_BookRow]:
    """`shadow_decisions` rows of a lane's no-cash book as (side, price, size, fee, result,
    clv, clv_status); the fee is read back from net_edge (fair - price - fee per contract)."""
    rows: list[_BookRow] = []
    for side, price, size, fair, net_edge, result, clv, status in ledger.conn.execute(
        "SELECT d.side,d.price,d.size,d.fair,d.net_edge,s.result,CAST(d.clv_kalshi AS REAL),"
        "d.clv_status FROM shadow_decisions d LEFT JOIN settlements s ON s.ticker=d.ticker "
        "WHERE d.reason=? ORDER BY d.id",
        (reason,),
    ):
        contracts = Decimal(size)
        fee = Decimal(0)
        if net_edge is not None:
            fee = ((Decimal(fair) - Decimal(price) - Decimal(net_edge)) * contracts).quantize(
                Decimal("0.0001")
            )
        rows.append((str(side), Decimal(price), contracts, fee, result, clv, status))
    return rows


def _book_summary(rows: list[_BookRow]) -> dict[str, object]:
    settled = [row for row in rows if row[4] in ("yes", "no")]
    pnl = sum(
        (
            (size if side == result else Decimal(0)) - price * size - fee
            for side, price, size, fee, result, _clv, _status in settled
        ),
        Decimal(0),
    )
    clvs = [clv for *_rest, clv, status in rows if status == "ok" and clv is not None]
    return {
        "bets": len(rows),
        "open": len(rows) - len(settled),
        "settled": len(settled),
        "wins": sum(1 for row in settled if row[0] == row[4]),
        "pnl": float(pnl),
        "clv_n": len(clvs),
        "clv_mean": statistics.mean(clvs) if clvs else None,
    }


def _sharp_lane_data(ledger: Ledger, settings: Settings | None = None) -> dict[str, object]:
    """The sharp lane: its paper orders by status, its fills (cash) per band, and the
    instant-fill twin (each game's first pick booked as filled at once, no cash)."""
    bands: dict[str, list[_BookRow]] = {"longshot": [], "main": []}
    for side, price, count, fee, result, clv, status, tags in ledger.conn.execute(
        "SELECT f.side,f.price,f.count,f.fee,s.result,CAST(f.clv_kalshi AS REAL),"
        "f.clv_status,f.tags FROM fills f LEFT JOIN settlements s ON s.ticker=f.ticker "
        f"WHERE {sharp_lane_sql('f')} ORDER BY f.id"
    ):
        tag_set = set(str(tags).split(","))
        band_name = "longshot" if "band_longshot" in tag_set else "main"
        bands[band_name].append(
            (str(side), Decimal(price), Decimal(count), Decimal(fee), result, clv, status)
        )
    orders = {
        str(status): int(count)
        for status, count in ledger.conn.execute(
            f"SELECT status,COUNT(*) FROM paper_orders WHERE {sharp_lane_sql()} GROUP BY status"
        )
    }
    resolved = sum(orders.get(status, 0) for status in ("filled", "expired", "cancelled"))
    at_ask = sum(
        1
        for (tags,) in ledger.conn.execute(
            f"SELECT f.tags FROM fills f WHERE {sharp_lane_sql('f')}"
        )
        if "taker" in str(tags).split(",")
    )
    halted = None
    if settings is not None and settings.sharp_lane == "paper":
        halted = sharp_lane_halt_reason(settings, ledger, datetime.now(timezone.utc))
    return {
        "mode": None if settings is None else settings.sharp_lane,
        "bands_on": None if settings is None else list(settings.sharp_lane_bands),
        "halted": halted,
        "bands": {name: _book_summary(rows) for name, rows in bands.items()},
        "instant": _book_summary(_no_cash_book(ledger, SHARP_LANE_REASON)),
        "orders": orders,
        "placed": sum(orders.values()),
        "fill_rate": orders.get("filled", 0) / resolved if resolved else None,
        "bought_at_ask": at_ask,
    }


def _clv_cohort_data(ledger: Ledger) -> dict[str, object]:
    windows = ("72h+", "24-72h", "2-24h")
    edge_labels = ("<0", "0-1", "1-2", "2-3", "3-5", "5+")
    edge_groups: dict[tuple[str, str, str], list[tuple[float, float | None]]] = {}
    window_groups: dict[tuple[str, str, str], list[tuple[float, float | None]]] = {}
    excluded: dict[tuple[str, str], int] = {}

    shadow_rows = ledger.conn.execute(
        "SELECT COALESCE(rules_version,'v1'),ticker,window,CAST(net_edge AS REAL)*100,"
        "CAST(clv_kalshi_bid AS REAL),CAST(clv_kalshi AS REAL),clv_status "
        "FROM shadow_decisions WHERE reason IN ('net_edge','entry_window')"
    ).fetchall()
    fill_columns = {
        str(row[1]) for row in ledger.conn.execute("PRAGMA table_info(fills)").fetchall()
    }
    fill_edge = "CAST(f.net_edge AS REAL)*100" if "net_edge" in fill_columns else "NULL"
    fill_rows = ledger.conn.execute(
        "SELECT COALESCE(f.rules_version,'v1'),f.ticker,"
        "CASE WHEN (julianday(COALESCE(f.commence_time,f.commence_time_backfill))"
        "-julianday(f.created_at))*24>=72 THEN '72h+' "
        "WHEN (julianday(COALESCE(f.commence_time,f.commence_time_backfill))"
        "-julianday(f.created_at))*24>=24 THEN '24-72h' "
        "WHEN (julianday(COALESCE(f.commence_time,f.commence_time_backfill))"
        "-julianday(f.created_at))*24>=2 THEN '2-24h' END,"
        f"{fill_edge},CAST(f.clv_kalshi_bid AS REAL),CAST(f.clv_kalshi AS REAL),f.clv_status "
        "FROM fills f WHERE f.rules_version IN ('v2','v3')"
    ).fetchall()

    for row in [*shadow_rows, *fill_rows]:
        version = str(row[0])
        ticker = str(row[1])
        window = row[2]
        edge = None if row[3] is None else float(row[3])
        bid = None if row[4] is None else float(row[4])
        clv = None if row[5] is None else float(row[5])
        status = "unclassified" if row[6] is None else str(row[6])
        if status != "ok":
            key = (version, status)
            excluded[key] = excluded.get(key, 0) + 1
            continue
        if bid is None:
            continue
        league = KALSHI_SERIES_TO_SPORT.get(ticker.split("-", 1)[0], "unknown")
        if edge is not None:
            if edge < 0:
                edge_bucket = edge_labels[0]
            elif edge < 1:
                edge_bucket = edge_labels[1]
            elif edge < 2:
                edge_bucket = edge_labels[2]
            elif edge < 3:
                edge_bucket = edge_labels[3]
            elif edge < 5:
                edge_bucket = edge_labels[4]
            else:
                edge_bucket = edge_labels[5]
            for group_league in (league, "all"):
                edge_groups.setdefault((edge_bucket, version, group_league), []).append((bid, clv))
        if window in windows:
            for group_league in (league, "all"):
                window_groups.setdefault((str(window), version, group_league), []).append(
                    (bid, clv)
                )

    def summarize(
        groups: dict[tuple[str, str, str], list[tuple[float, float | None]]],
        dimension: str,
        order: tuple[str, ...],
    ) -> list[dict[str, object]]:
        result = []
        for (label, version, league), values in sorted(
            groups.items(), key=lambda item: (order.index(item[0][0]), item[0][1], item[0][2])
        ):
            bids = [value[0] for value in values]
            clvs = [value[1] for value in values if value[1] is not None]
            ci95 = _mean_ci95(bids)
            verdict = "open"
            if len(bids) >= 50 and ci95 is not None:
                if ci95[0] > 0:
                    verdict = "supported"
                elif ci95[1] < 0:
                    verdict = "rejected"
            result.append(
                {
                    dimension: label,
                    "rules_version": version,
                    "league": league,
                    "n": len(bids),
                    "mean_clv_kalshi_bid": statistics.mean(bids),
                    "ci95": None if ci95 is None else [ci95[0], ci95[1]],
                    "mean_clv_kalshi": statistics.mean(clvs) if clvs else None,
                    "verdict": verdict,
                }
            )
        return result

    excluded_counts = [
        {"rules_version": version, "clv_status": status, "n": count}
        for (version, status), count in sorted(excluded.items())
    ]
    return {
        "clv_by_edge": {
            "buckets": summarize(edge_groups, "edge_bucket", edge_labels),
            "excluded_by_status": excluded_counts,
        },
        "clv_by_window": {
            "windows": summarize(window_groups, "window", windows),
            "excluded_by_status": excluded_counts,
        },
    }


def _entry_window_clv_summary(ledger: Ledger, version: str, window: str) -> dict[str, object]:
    rows = ledger.conn.execute(
        "SELECT CAST(clv_kalshi AS REAL),CAST(clv_exit AS REAL) FROM shadow_decisions "
        "WHERE rules_version=? AND window=? AND reason='entry_window' "
        "AND would_trade=1 AND clv_status='ok' AND clv_kalshi IS NOT NULL",
        (version, window),
    ).fetchall()
    clvs = [float(row[0]) for row in rows]
    exits = [float(row[1]) for row in rows if row[1] is not None]
    ci95 = _mean_ci95(clvs)
    return {
        "n": len(clvs),
        "mean_clv": statistics.mean(clvs) if clvs else None,
        "ci95": None if ci95 is None else [ci95[0], ci95[1]],
        "mean_clv_exit": statistics.mean(exits) if exits else None,
    }


def _single_sharp_clv_data(ledger: Ledger) -> dict[str, object]:
    rows = ledger.conn.execute(
        "SELECT ticker,CAST(clv_kalshi_bid AS REAL),CAST(clv_kalshi AS REAL),clv_status "
        "FROM shadow_decisions WHERE rules_version='v3' AND would_trade=1 "
        "AND reason='single_sharp'"
    ).fetchall()
    grouped: dict[str, list[tuple[float, float | None]]] = {}
    excluded: dict[str, int] = {}
    for ticker, raw_bid, raw_clv, raw_status in rows:
        status = "unclassified" if raw_status is None else str(raw_status)
        if status != "ok":
            excluded[status] = excluded.get(status, 0) + 1
            continue
        if raw_bid is None:
            continue
        league = KALSHI_SERIES_TO_SPORT.get(str(ticker).split("-", 1)[0], "unknown")
        grouped.setdefault(league, []).append(
            (float(raw_bid), None if raw_clv is None else float(raw_clv))
        )
    all_scores = [score for scores in grouped.values() for score in scores]

    def summarize(scores: list[tuple[float, float | None]]) -> dict[str, object]:
        bids = [score[0] for score in scores]
        clvs = [score[1] for score in scores if score[1] is not None]
        ci95 = _mean_ci95(bids)
        verdict = "open"
        if len(bids) >= 50 and ci95 is not None:
            if ci95[0] > 0:
                verdict = "supported"
            elif ci95[1] < 0:
                verdict = "rejected"
        return {
            "n": len(bids),
            "mean_clv_kalshi_bid": statistics.mean(bids) if bids else None,
            "ci95": None if ci95 is None else [ci95[0], ci95[1]],
            "mean_clv_kalshi": statistics.mean(clvs) if clvs else None,
            "verdict": verdict,
        }

    return {
        **summarize(all_scores),
        "excluded_by_status": [
            {"clv_status": status, "n": count} for status, count in sorted(excluded.items())
        ],
        "per_league": [
            {"league": league, **summarize(scores)} for league, scores in sorted(grouped.items())
        ],
    }


def _injury_data(ledger: Ledger) -> dict[str, object]:
    """CLV / P&L / win rate on settled fills, split by the injury tag.

    ESPN-tagged rows (NFL) and line_move_proxy rows (CFB) are kept in separate
    groups — the proxy is a line-movement stand-in, never merged with real
    injury data. Only fills with a CLV value count, per the spec.
    """
    rows = ledger.conn.execute(
        "SELECT f.event_ticker, f.injury_flag, f.injury_detail, f.injury_source,"
        " COALESCE(f.clv_kalshi_bid, f.clv_kalshi, f.clv_exit),"
        " f.price, f.count, f.fee, f.side, s.result, f.tags"
        " FROM fills f JOIN settlements s ON s.ticker = f.ticker"
    ).fetchall()

    def bucket(row: tuple[object, ...]) -> tuple[str, str] | None:
        event_ticker, flag, detail, source, clv = row[0], row[1], row[2], row[3], row[4]
        if clv is None:
            return None
        series = str(event_ticker or "").split("-", 1)[0]
        sport = KALSHI_SERIES_TO_SPORT.get(series, "unknown")
        if source == "line_move_proxy":
            if flag == 1:
                label = "line moved 4¢+ against us (proxy)"
            elif flag == 0:
                label = "no adverse move (proxy)"
            else:
                label = "no line data (proxy)"
            return "proxy", f"{sport}|{label}"
        if flag == 1:
            label = (
                "our team's player hit"
                if str(detail or "").startswith("own:")
                else "opponent's player hit"
            )
        elif flag == 0:
            label = "no key injury reported"
        else:
            label = "unknown (no injury coverage)"
        return "espn", f"{sport}|{label}"

    clvs: dict[tuple[str, str], list[float]] = {}
    pnls: dict[tuple[str, str], list[float]] = {}
    wins: dict[tuple[str, str], int] = {}
    for row in rows:
        b = bucket(row)
        if b is None:
            continue
        key = (b[0], b[1])
        clvs.setdefault(key, []).append(float(row[4]))
        count = float(row[6])
        won = str(row[8]) == str(row[9])
        wins[key] = wins.get(key, 0) + (1 if won else 0)
        pnl = (1.0 if won else 0.0) - float(row[5]) - float(row[7]) / max(count, 1e-9)
        pnls.setdefault(key, []).append(pnl)
        # Phase 2 gate measurement: tagged vs untagged over the same period.
        gate_label = (
            "gate would have blocked"
            if "injury_gate_would_block" in str(row[10] or "")
            else "not flagged by the gate"
        )
        gkey = ("gate", f"all|{gate_label}")
        clvs.setdefault(gkey, []).append(float(row[4]))
        wins[gkey] = wins.get(gkey, 0) + (1 if won else 0)
        pnls.setdefault(gkey, []).append(pnl)

    def pack(kind: str) -> list[dict[str, object]]:
        out = []
        for (k, key), vals in sorted(clvs.items()):
            if k != kind:
                continue
            sport, label = key.split("|", 1)
            n = len(vals)
            out.append(
                {
                    "sport": sport,
                    "bucket": label,
                    "n": n,
                    "mean_clv": statistics.mean(vals),
                    "mean_pnl": statistics.mean(pnls[(k, key)]),
                    "win_rate": wins[(k, key)] / n,
                }
            )
        return out

    return {"espn": pack("espn"), "proxy": pack("proxy"), "gate": pack("gate")}


def _cadence_data(ledger: Ledger) -> dict[str, object]:
    """Recent cadence_days rows plus this month's pull totals — the pace check
    for the credit cadence: are we spending ~500/month on the weighted days?"""
    rows = ledger.conn.execute(
        "SELECT day,mode,static_w,dyn_count,blended_w,budget,pulled,feeds_json"
        " FROM cadence_days ORDER BY day DESC LIMIT 14"
    ).fetchall()
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    total = ledger.conn.execute(
        "SELECT COALESCE(SUM(pulled),0), COALESCE(SUM(budget),0) FROM cadence_days"
        " WHERE day LIKE ?",
        (month + "-%",),
    ).fetchone()
    return {
        "rows": [
            {
                "day": r[0],
                "mode": r[1],
                "static_w": r[2],
                "dyn_count": r[3],
                "blended_w": r[4],
                "budget": r[5],
                "pulled": r[6],
                "feeds": r[7],
            }
            for r in rows
        ],
        "month_pulled": total[0] if total else 0,
    }


def _credit_gap_data(ledger: Ledger, now: datetime | None = None) -> dict[str, object]:
    """This month's lost credits: credits the Odds API counted that no saved run
    recorded (a run whose ledger save failed), one row per gap found at a run start."""
    now = now or datetime.now(timezone.utc)
    rows = ledger.credit_gaps_in_month(now)
    return {
        "month_total": sum(api - seen for _at, api, seen in rows),
        "rows": [
            {"at": at, "api_used": api, "ledger_used": seen, "lost": api - seen}
            for at, api, seen in rows
        ],
    }


def _when(value: object) -> datetime | None:
    """Parse a ledger timestamp as aware UTC (naive means UTC; Python 3.10 has no `Z`)."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _blocks_week_start(now: datetime) -> str:
    """Midnight UTC seven days before `now`: the start of the dashboard's 7-day block
    windows, day-aligned because a blocks row (seen_count repeats) stays in one UTC day."""
    day = (now.astimezone(timezone.utc) - timedelta(days=7)).date()
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc).isoformat()


# Data feeds the bot reads, newest row per feed: (label, table, time column, filter).
_FRESHNESS_FEEDS: tuple[tuple[str, str, str, str], ...] = (
    ("Kalshi markets", "market_snapshots", "fetched_at", ""),
    # A repeated quote moves last_seen_at instead of adding a row.
    ("Kalshi quotes", "quote_snapshots", "COALESCE(last_seen_at,created_at)", ""),
    ("Kalshi order books", "orderbook_snapshots", "fetched_at", ""),
    ("Kalshi closing prices", "closing_quotes", "fetched_at", ""),
    ("Polymarket reference", "reference_quotes", "fetched_at", "WHERE source='polymarket'"),
    # An unchanged injury entry moves last_seen_at instead of adding a row.
    ("Injury reports", "injury_snapshots", "COALESCE(last_seen_at,fetched_at)", ""),
)


def _v5_health_data(ledger: Ledger, now: datetime | None = None) -> dict[str, object]:
    """v5 Phase 8.1 panels: model-expected vs realized P&L, maker drift lives in
    `quality.maker_shadow_scoring`, data-freshness lag per feed, runs per day against
    the 48 scheduled slots, and gate rejections per reason per day."""
    now = now or datetime.now(timezone.utc)
    week_ago = (now - timedelta(days=7)).isoformat()

    # Realized minus model-expected P&L over settled fills. Expected per fill is
    # (fair - price) * count - fee; realized is recomputed per fill (settlements.pnl is
    # per ticker). The model SD is the spread of realized P&L if `fair` were the truth.
    expected = realized = variance = 0.0
    settled = 0
    for side, price, count, fee, fair, result in ledger.conn.execute(
        "SELECT f.side,f.price,f.count,f.fee,f.fair_prob,s.result FROM fills f "
        "JOIN settlements s ON s.ticker=f.ticker"
    ):
        p, n, f, q = float(price), float(count), float(fee), float(fair)
        settled += 1
        expected += (q - p) * n - f
        realized += n * (1 - p) - f if result == side else -(n * p + f)
        variance += n * n * q * (1 - q)
    sd = variance**0.5
    pnl = {
        "n": settled,
        "expected": expected,
        "realized": realized,
        "gap": realized - expected,
        "model_sd": sd,
        "gap_in_sd": (realized - expected) / sd if sd else None,
    }

    freshness: list[dict[str, object]] = []
    odds_rows: dict[str, list[tuple[object, object]]] = {}
    for feed, created_at, book_update in ledger.conn.execute(
        "SELECT feed,created_at,max_book_update FROM odds_snapshots WHERE created_at>=?",
        (week_ago,),
    ):
        odds_rows.setdefault(str(feed), []).append((created_at, book_update))
    for feed, latest in ledger.conn.execute(
        "SELECT feed,MAX(created_at) FROM odds_snapshots GROUP BY feed ORDER BY feed"
    ).fetchall():
        lags = []
        for created_at, book_update in odds_rows.get(str(feed), []):
            pulled, updated = _when(created_at), _when(book_update)
            if pulled and updated:
                lags.append((pulled - updated).total_seconds() / 60)
        freshness.append(_freshness_row(f"Odds: {feed}", latest, now, lags))
    for label, table, column, where in _FRESHNESS_FEEDS:
        latest = ledger.conn.execute(f"SELECT MAX({column}) FROM {table} {where}").fetchone()[0]
        freshness.append(_freshness_row(label, latest, now, []))

    days: dict[str, dict[str, object]] = {}
    for ran_at, reason in ledger.conn.execute(
        "SELECT ran_at,trigger_reason FROM runs WHERE ran_at>=?",
        ((now - timedelta(days=14)).isoformat(),),
    ):
        at = _when(ran_at)
        if at is None:
            continue
        day = days.setdefault(at.date().isoformat(), {"runs": 0, "slots": set(), "triggered": 0})
        day["runs"] = cast(int, day["runs"]) + 1
        if reason is None:
            cast(set[tuple[int, int]], day["slots"]).add((at.hour, at.minute // 30))
        else:
            day["triggered"] = cast(int, day["triggered"]) + 1
    today = now.date().isoformat()
    minutes_today = now.hour * 60 + now.minute
    runs_per_day = [
        {
            "day": day,
            "runs": row["runs"],
            "slots_ran": len(cast(set[tuple[int, int]], row["slots"])),
            "triggered": row["triggered"],
            # Slots fire at :17 and :47; today only counts the ones already due.
            "scheduled": (
                sum(1 for k in range(48) if k * 30 + 17 <= minutes_today) if day == today else 48
            ),
        }
        for day, row in sorted(days.items(), reverse=True)
    ]

    rejections = [
        {"day": day, "reason": reason, "n": n}
        for day, reason, n in ledger.conn.execute(
            "SELECT substr(created_at,1,10),reason,SUM(seen_count) FROM blocks "
            "WHERE created_at>=? GROUP BY 1,2 ORDER BY 1 DESC,3 DESC",
            (_blocks_week_start(now),),
        )
    ]
    return {
        "pnl_vs_model": pnl,
        "freshness": freshness,
        "runs_per_day": runs_per_day,
        "rejections": rejections,
    }


def _freshness_row(
    label: str, latest: object, now: datetime, lags: list[float]
) -> dict[str, object]:
    at = _when(latest)
    return {
        "feed": label,
        "latest": latest,
        "age_min": None if at is None else (now - at).total_seconds() / 60,
        "book_age_n": len(lags),
        "book_age_p50_min": statistics.median(lags) if lags else None,
        "book_age_p90_min": (
            statistics.quantiles(lags, n=10)[-1] if len(lags) >= 2 else (lags[0] if lags else None)
        ),
    }


def dashboard_data(ledger: Ledger, settings: Settings | None = None) -> dict[str, object]:
    perf = ledger.performance()
    return {
        "cadence": _cadence_data(ledger),
        "credit_gaps": _credit_gap_data(ledger),
        "v5": _v5_health_data(ledger),
        "clv_report": clv_report(ledger.conn),
        "injuries": _injury_data(ledger),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "measurement": _measurement_data(ledger, settings),
        "performance": {
            "cash": _num(perf.cash),
            "starting_cash": _num(perf.starting_cash),
            "open_positions": perf.open_positions,
            "open_cost": _num(perf.open_cost),
            "settled_count": perf.settled_count,
            "realized_pnl": _num(perf.realized_pnl),
            "fees_paid": _num(perf.fees_paid),
            "wins": perf.wins,
            "brier": _num(perf.brier_score),
            "market_brier": _num(perf.market_brier_score),
        },
        "by_strategy": [
            {
                "strategy": name,
                "settled_count": sp.settled_count,
                "wins": sp.wins,
                "realized_pnl": _num(sp.realized_pnl),
                "fees_paid": _num(sp.fees_paid),
                "open_positions": sp.open_positions,
                "brier": _num(sp.brier_score),
                "market_brier": _num(sp.market_brier_score),
            }
            for name, sp in ledger.performance_by_strategy().items()
        ],
        "by_league": [
            {
                "league": name,
                "settled_count": lp.settled_count,
                "wins": lp.wins,
                "realized_pnl": _num(lp.realized_pnl),
                "fees_paid": _num(lp.fees_paid),
                "open_positions": lp.open_positions,
                "brier": _num(lp.brier_score),
                "market_brier": _num(lp.market_brier_score),
            }
            for name, lp in ledger.performance_by_league().items()
        ],
        "predictions": [
            {
                "when": p.created_at,
                "strategy": p.strategy,
                "ticker": p.ticker,
                "summary": p.summary,
                "side": p.side.value,
                "price": _num(p.limit_price),
                "fair": _num(p.fair_prob),
                "edge": _num(p.edge),
                "size": _num(p.size),
                "traded": p.acted,
                "result": None if p.result is None else p.result.value,
                "won": p.won,
                "why": p.rationale,
            }
            for p in ledger.predictions()
        ],
        "trades": [
            {
                "when": t.created_at,
                "strategy": t.strategy,
                "ticker": t.ticker,
                "summary": t.summary,
                "side": t.side.value,
                "price": _num(t.price),
                "count": _num(t.count),
                "fee": _num(t.fee),
                "cost": _num(t.cost),
                "fair": _num(t.fair_prob),
                "result": None if t.result is None else t.result.value,
                "settled_at": t.settled_at,
                "pnl": _num(t.pnl),
                "commence": t.commence,
                "event_title": t.event_title,
                "rules_version": t.rules_version,
            }
            for t in ledger.trades()
        ],
        "runs": [
            {
                "when": r.ran_at,
                "strategies": r.strategies,
                "scanned": r.scanned,
                "signals": r.signals,
                "filled": r.filled,
                "settled": r.settled,
                "cash": _num(r.cash),
                "equity": _num(r.cash + r.open_cost),
            }
            for r in ledger.runs()
        ],
    }


def render_dashboard(ledger: Ledger, settings: Settings | None = None) -> str:
    payload = json.dumps(dashboard_data(ledger, settings), separators=(",", ":"))
    # A closing </script> inside market text must not terminate the data block.
    payload = payload.replace("</", "<\\/")
    return (
        _front_page(_TEMPLATE, ledger, settings)
        .replace("__FAKE_BOOKS__", _fake_books_html(ledger))
        .replace("__DATA__", payload)
        .replace("__TITLE__", html.escape("Paper-trading dashboard"))
    )


def _front_page(template: str, ledger: Ledger, settings: Settings | None = None) -> str:
    """The plain-words front page (front_page.py) above the diagnosing details."""
    from prediction_bot import front_page as fp

    now = datetime.now(timezone.utc)
    return (
        template.replace("__FRONT_CSS__", fp.FRONT_CSS)
        .replace("__FRONT_JS__", fp.FRONT_JS)
        .replace("__LAST_RUN__", fp.last_run_html(ledger.conn, now))
        .replace("__FRONT_TOP__", fp.front_top(ledger.conn, ledger.starting_cash, now))
        .replace("__FRONT_REST__", fp.front_rest(ledger.conn, settings or Settings()))
    )


def _fake_books_html(ledger: Ledger) -> str:
    """The "Fake books" section (books_report.py); a failure only blanks the section."""
    from prediction_bot.books_report import books_html, books_report

    try:
        return books_html(books_report(ledger.conn))
    except Exception as exc:  # noqa: BLE001 - measurement must never break the page
        return f'<p class="hint">Fake books unavailable: {html.escape(str(exc))}</p>'


_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root { --bg:#f4f5f7; --card:#fff; --fg:#1d2330; --muted:#667085; --line:#e4e7ec;
          --good:#12875b; --goodbg:#e7f6ef; --bad:#c4321f; --badbg:#fdecea;
          --warn:#a15c00; --warnbg:#fff4e0; --accent:#2f5fd0; }
  * { box-sizing:border-box; }
  body { margin:0; font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
         background:var(--bg); color:var(--fg); }
  header { background:#1d2330; color:#fff; padding:20px 24px; }
  header h1 { margin:0; font-size:22px; }
  header .sub { color:#c5cad3; font-size:13px; margin-top:4px; }
  .badge { display:inline-block; background:#fff3; border-radius:999px; padding:2px 10px;
           font-size:12px; margin-left:8px; vertical-align:middle; }
  main { max-width:1180px; margin:0 auto; padding:20px 16px 40px; display:grid; gap:20px; }
  main > * { min-width:0; } /* let wide tables scroll inside .tablewrap on phones */
  section.block { background:var(--card); border:1px solid var(--line); border-radius:14px;
                  padding:20px; }
  section.block > h2 { margin:0 0 4px; font-size:18px; }
  .hint { color:var(--muted); font-size:13px; margin:0 0 14px; }
  .story { font-size:17px; margin:0 0 16px; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; }
  .stat { border:1px solid var(--line); border-radius:12px; padding:14px; }
  .stat .k { color:var(--muted); font-size:13px; }
  .stat .v { font-size:26px; font-weight:700; margin:2px 0; }
  .stat .d { color:var(--muted); font-size:13px; }
  .good { color:var(--good); } .bad { color:var(--bad); } .muted { color:var(--muted); }
  .verdicts { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:12px; }
  .verdict { border-radius:12px; padding:14px; border:1px solid var(--line); }
  .verdict.good { background:var(--goodbg); border-color:#bfe6d3; color:var(--fg); }
  .verdict.bad { background:var(--badbg); border-color:#f5c6bf; color:var(--fg); }
  .verdict.warn { background:var(--warnbg); border-color:#f3d9a8; color:var(--fg); }
  .verdict h3 { margin:0 0 6px; font-size:15px; }
  .verdict .big { font-size:20px; font-weight:700; }
  .verdict p { margin:6px 0 0; font-size:13px; color:#3d4555; }
  .evidence-head { margin:18px 0 4px; font-size:16px; }
  .meter { display:grid; grid-template-columns:minmax(150px,220px) 1fr auto; gap:10px; align-items:center; margin:6px 0; font-size:13px; }
  .meter .bar { height:10px; border-radius:999px; background:var(--line); overflow:hidden; }
  .meter .bar span { display:block; height:100%; background:var(--good); }
  .tabs { display:flex; gap:8px; flex-wrap:wrap; margin:0 0 14px; }
  .tabs button { border:1px solid var(--line); background:#fff; border-radius:999px;
                 padding:6px 14px; cursor:pointer; font:inherit; font-size:14px; }
  .tabs button.on { background:var(--accent); color:#fff; border-color:var(--accent); }
  .note { background:var(--warnbg); border-radius:10px; padding:8px 12px; font-size:13px;
          margin:0 0 12px; }
  .tablewrap { overflow:auto; border:1px solid var(--line); border-radius:10px; }
  table { border-collapse:collapse; width:100%; }
  th, td { padding:9px 12px; text-align:left; border-bottom:1px solid var(--line);
           font-variant-numeric:tabular-nums; vertical-align:top; }
  th { background:#f9fafb; color:var(--muted); font-size:13px; font-weight:600; }
  tr:last-child td { border-bottom:0; }
  td.num, th.num { text-align:right; white-space:nowrap; }
  td.what { font-weight:600; min-width:240px; }
  td.what .hint { font-weight:400; margin:2px 0 0; }
  #open td { white-space:normal; }
  #open td.num { white-space:nowrap; }
  td.why { color:var(--muted); font-size:13px; min-width:220px; }
  caption { caption-side:top; text-align:left; padding:10px 12px; color:var(--muted);
            font-size:13px; }
  .pill { display:inline-block; padding:1px 10px; border-radius:999px; font-size:12px;
          font-weight:600; white-space:nowrap; }
  .pill.won { background:var(--goodbg); color:var(--good); }
  .pill.lost { background:var(--badbg); color:var(--bad); }
  .pill.open { background:#eef2fb; color:var(--accent); }
  .pill.skip { background:#f2f4f7; color:var(--muted); }
  .empty { padding:18px; text-align:center; color:var(--muted); }
  .two { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(460px,100%),1fr)); gap:20px; }
  svg { width:100%; height:200px; display:block; }
  details { border:1px solid var(--line); border-radius:12px; padding:0 16px; margin-top:12px; }
  details > summary { cursor:pointer; padding:12px 0; font-weight:600; }
  details .tablewrap { margin-bottom:14px; }
  .filter { width:100%; max-width:360px; padding:8px 12px; border:1px solid var(--line);
            border-radius:8px; font:inherit; margin-bottom:10px; }
  footer { text-align:center; color:var(--muted); font-size:12px; padding:0 0 30px; }
__FRONT_CSS__
</style>
</head>
<body>
<header>
  __LAST_RUN__
  <h1>Kalshi bot <span class="badge">paper money only</span></h1>
  <div class="sub">No real orders are ever placed. <span id="generated"></span></div>
</header>
<main>
  __FRONT_TOP__
  <section class="block">
    <h2>Account value over time</h2>
    <p class="hint">Cash plus what open bets cost. The dashed line is the starting balance.</p>
    <svg id="equity"></svg>
    <p class="hint" id="last-run"></p>
  </section>
  __FRONT_REST__
  <details class="diagnose" id="diagnose">
  <summary>Details for diagnosing the bot</summary>
  <section class="block">
    <h2>Right now</h2>
    <p class="story" id="story"></p>
    <div class="cards" id="cards"></div>
  </section>

  <section class="block">
    <h2>Is it actually working?</h2>
    <p class="hint">Profit alone can be luck. These checks ask whether the bot is better than Kalshi's own prices.</p>
    <div class="tabs" id="rules-tabs">
      <button data-rules="v3">Newest rules (v3, trading now)</button>
      <button data-rules="v2">v2 rules (Oct 23 on, now in shadow)</button>
      <button data-rules="v1">Old rules (v1, before Oct 23)</button>
    </div>
    <div class="note" id="rules-note" hidden></div>
    <div class="verdicts" id="verdicts"></div>
    <h3 class="evidence-head">How much evidence is there?</h3>
    <p class="hint">Closing-price gain (CLV) is the main evidence: it shows up long before profit stops being luck. A result counts once 50 bets have it and the whole 95% range is above zero.</p>
    <div id="evidence"></div>
  </section>

  <section class="block">
    <h2>Measurement health</h2>
    <p class="hint">How to read the evidence: a cohort counts as evidence only with 30+ games and the whole 95% range of its closing-price gain <b>after fees</b> above zero (rejected when the whole range is below zero). The range is clustered by game, because rows from one game are not independent. Near-miss cohorts show the side the model favoured; their all-rows mean is minus half the spread by construction. Profit and loss is not evidence: at this sample size it is mostly variance.</p>
    <div class="cards" id="v5cards"></div>
    <div class="tablewrap" style="margin-top:14px"><table id="v5clv"></table></div>
    <details>
      <summary>Practice resting orders: fill rate and price drift after the fill</summary>
      <div class="tablewrap"><table id="v5maker"></table></div>
    </details>
    <details>
      <summary>How fresh is each data feed?</summary>
      <div class="tablewrap"><table id="v5fresh"></table></div>
    </details>
    <details>
      <summary>Runs per day against the 48 scheduled slots</summary>
      <div class="tablewrap"><table id="v5runs"></table></div>
    </details>
    <details>
      <summary>Why candidates were rejected, per day</summary>
      <div class="tablewrap"><table id="v5reject"></table></div>
    </details>
  </section>

  <section class="block">
    <h2>Open bets</h2>
    <p class="hint">Bets waiting for the game to finish. Each row is one bet: the match, what has to happen for it to win, how many contracts at what price, and what you win or lose. A contract pays $1 if the bet wins and $0 if it loses. All paper money.</p>
    <div class="tablewrap"><table id="open"></table></div>
  </section>

  <div class="two">
    <section class="block">
      <h2>Recent results</h2>
      <p class="hint">The latest bets that have finished.</p>
      <div class="tablewrap"><table id="recent"></table></div>
    </section>
  </div>

  <section class="block">
    <h2>Details</h2>
    <p class="hint">Everything behind the numbers above. Click a heading to open it.</p>
    <details>
      <summary>Every bet, grouped by game outcome</summary>
      <div class="tablewrap"><table id="positions"></table></div>
    </details>
    <details>
      <summary>Accuracy, calibration and the luck test</summary>
      <div class="tablewrap"><table id="calibration"></table></div>
      <div class="tablewrap"><table id="brier"></table></div>
      <div class="tablewrap"><table id="montecarlo"></table></div>
      <div class="tablewrap"><table id="concentration"></table></div>
    </details>
    <details>
      <summary>Closing-line value (did the price move our way before kickoff?)</summary>
      <div id="clv"></div>
    </details>
    <details>
      <summary>Closing-line evidence by cohort (pbot clv-report)</summary>
      <p class="hint">Cents per contract, counting only rows with a clean closing price. Mid and bid are Kalshi 5 minutes before kickoff; sharp is the devigged Pinnacle (or Circa/BetOnline) line in the last 20 minutes before kickoff; Polymarket is its mid in the last 35 minutes before kickoff (reference only, never traded). Net is after the per-contract Kalshi fee at the entry price (taker fee, or maker fee for maker cohorts). A cohort is supported at 30+ games with the whole game-clustered 95% range of net gain above zero, rejected with the whole range below zero, and open otherwise. Profit and loss is not evidence.</p>
      <label class="hint" for="clvr-cohort">Cohort </label><select id="clvr-cohort"></select>
      <div class="tablewrap"><table id="clvreport"></table></div>
      <div class="tablewrap" style="margin-top:10px"><table id="clvdose"></table></div>
    </details>
    <details>
      <summary>Why bets were skipped, and data quality</summary>
      <div class="tablewrap"><table id="blocks"></table></div>
      <div class="tablewrap"><table id="quality"></table></div>
    </details>
    <details>
      <summary id="underdogsummary">Underdog bets (sides priced 10¢ to 25¢)</summary>
      <div class="tablewrap"><table id="underdog"></table></div>
      <p class="hint" id="underdognote"></p>
    </details>
    <details>
      <summary>Sharp lane (sharp-backed bets at every price)</summary>
      <div class="tablewrap"><table id="sharplane"></table></div>
      <p class="hint" id="sharplanenote"></p>
    </details>
    <details>
      <summary>Shadow tests (tracked, never traded)</summary>
      <div class="tablewrap"><table id="maker"></table></div>
      <div class="tablewrap"><table id="shadow"></table></div>
      <div class="tablewrap"><table id="experiments"></table></div>
    </details>
    <details>
      <summary>Injuries during the hold</summary>
      <p class="hint">Did injury news between entry and kickoff cost us? A bet is flagged when a key-position player went Out or Doubtful in that window. \u201cUnknown\u201d means we had no injury coverage for that game yet \u2014 ESPN only shows the current list, so the backfill can only tag open positions and historical bets stay unknown.</p>
      <div class="tablewrap"><table id="injuries"></table></div>
      <p class="hint">College football has no league-wide injury report, so we use a proxy: the book consensus moving 4¢+ against our side before kickoff. It is not real injury data and is never merged with the NFL rows above.</p>
      <div class="tablewrap"><table id="injuriesproxy"></table></div>
      <p class="hint">Pre-entry gate check: the gate runs in log mode, so bets it flagged still went through. If the flagged group shows worse CLV with 20+ bets, we flip to block.</p>
      <div class="tablewrap"><table id="injuriesgate"></table></div>
    </details>
    <details>
      <summary>Credit cadence</summary>
      <p class="hint">Are we spending the month's ~500 odds credits on the right days? Weight is the day's share of remaining budget: the calendar base times any cluster bump or dead-zone cut, blended up to ±50% with how many mapped games sit in the pull window (dyn). Pulled is what the slots actually spent. On/after the 20th, an under-spend month lets slots pull extra feeds.</p>
      <div class="tablewrap"><table id="cadence"></table></div>
    </details>
    <details>
      <summary>Lost credits (spent, never saved)</summary>
      <p class="hint">Odds credits the API counted that no saved run recorded, usually a run whose ledger save failed after it pulled. Found at the start of the next run: the API's credits-used count against the last count the ledger saved this month. A gap of one credit is ignored.</p>
      <div class="tablewrap"><table id="creditgaps"></table></div>
    </details>
    <details>
      <summary>Results by league</summary>
      <div class="tablewrap"><table id="byleague"></table></div>
    </details>
    <details>
      <summary>Fake books (what other ways of trading would have earned)</summary>
      __FAKE_BOOKS__
    </details>
    <details>
      <summary>Everything the bot considered</summary>
      <input class="filter" id="q" placeholder="Search team, league or ticker">
      <div class="tablewrap"><table id="predictions"></table></div>
    </details>
  </section>
  </details>
</main>
<footer>Paper-trading dashboard. Times are shown in your local time zone.</footer>
<script id="data" type="application/json">__DATA__</script>
<script>
(function () {
  const D = JSON.parse(document.getElementById('data').textContent);
  const M = D.measurement || {};
  const P = D.performance || {};
  const Q = M.quality || {};
  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  const num = x => typeof x === 'number' && isFinite(x);
  const money = (x, signed) => {
    if (!num(x)) return '–';
    const s = '$' + Math.abs(x).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
    if (x < 0) return '−' + s;
    return signed && x > 0 ? '+' + s : s;
  };
  const cents = x => num(x) ? Math.round(x * 100) + '¢' : '–';
  const pct = x => num(x) ? Math.round(x * 100) + '%' : '–';
  const signedCents = x => num(x) ? (x > 0 ? '+' : '') + x.toFixed(1) + '¢' : '–';
  const tone = x => num(x) ? (x > 0 ? 'good' : x < 0 ? 'bad' : '') : 'muted';
  const when = s => {
    if (!s) return '–';
    const iso = /[zZ]|[+-][0-9][0-9]:[0-9][0-9]$/.test(s) ? s : s + 'Z';
    const d = new Date(iso);
    return isNaN(d) ? s : d.toLocaleString(undefined, {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});
  };
  const leagueName = k => ({americanfootball_nfl: 'NFL', americanfootball_ncaaf: 'College football', baseball_mlb: 'MLB', basketball_nba: 'NBA', icehockey_nhl: 'NHL', soccer_usa_mls: 'MLS', soccer_epl: 'Premier League', soccer_spain_la_liga: 'La Liga', soccer_italy_serie_a: 'Serie A', soccer_germany_bundesliga: 'Bundesliga', soccer_france_ligue_one: 'Ligue 1', soccer_mexico_ligamx: 'Liga MX', soccer_uefa_champs_league: 'Champions League', basketball_ncaab: 'College basketball'}[k] || String(k || 'unknown').replace(/_/g, ' '));
  const league = t => {
    const s = String(t || '').split('-')[0].replace('GAME', '').replace(/^KX/, '');
    const names = {NFL: 'NFL', NCAAF: 'College football', MLB: 'MLB', NBA: 'NBA', NHL: 'NHL', MLS: 'MLS', EPL: 'Premier League', LALIGA: 'La Liga', UCL: 'Champions League', WNBA: 'WNBA', NCAAB: 'College basketball', SERIEA: 'Serie A', BUNDESLIGA: 'Bundesliga', LIGUE1: 'Ligue 1', UFCFIGHT: 'UFC'};
    return names[s] || s;
  };
  const table = (id, caption, heads, rows, emptyText) => {
    const numeric = heads.map(h => h.charAt(0) === '#');
    const head = '<tr>' + heads.map((h, i) => '<th class="' + (numeric[i] ? 'num' : '') + '">' + esc(numeric[i] ? h.slice(1) : h) + '</th>').join('') + '</tr>';
    const body = rows.length ? rows.map(r => '<tr>' + r.map((c, i) => {
      const cell = typeof c === 'object' && c !== null ? c : {v: c};
      const cls = [numeric[i] ? 'num' : '', cell.cls || ''].join(' ').trim();
      return '<td class="' + cls + '">' + (cell.html != null ? cell.html : esc(cell.v)) + '</td>';
    }).join('') + '</tr>').join('') : '<tr><td class="empty" colspan="' + heads.length + '">' + esc(emptyText || 'Nothing here yet.') + '</td></tr>';
    $(id).innerHTML = (caption ? '<caption>' + esc(caption) + '</caption>' : '') + '<thead>' + head + '</thead><tbody>' + body + '</tbody>';
  };
  const pill = (cls, text) => ({html: '<span class="pill ' + cls + '">' + esc(text) + '</span>'});

  $('generated').textContent = 'Updated ' + when(D.generated_at) + '.';

  const trades = D.trades || [];
  const openTrades = trades.filter(t => t.pnl == null);
  const settled = trades.filter(t => t.pnl != null);
  const positions = M.positions || [];
  const settledPositions = positions.filter(p => p.result === 'W' || p.result === 'L');
  const wonPositions = settledPositions.filter(p => p.result === 'W').length;
  const equity = (P.cash || 0) + (P.open_cost || 0);
  const change = equity - (P.starting_cash || 0);
  const openGames = new Set(openTrades.map(t => t.ticker.split('-').slice(0, 2).join('-'))).size;
  const openBets = new Set(openTrades.map(t => t.ticker + '|' + t.side)).size;

  $('story').innerHTML = 'The bot started with <b>' + money(P.starting_cash) + '</b> of paper money and is now worth <b>' + money(equity) + '</b> (' +
    '<span class="' + tone(change) + '">' + money(change, true) + '</span>). ' +
    'It has finished <b>' + settledPositions.length + '</b> bets and won <b>' + wonPositions + '</b>, and has <b>' + openBets + '</b> bets open on ' + openGames + ' games. ' +
    'Remember: a handful of big wins can make the total look better than the bot really is. See the checks below.';

  const cards = [
    ['Account value', money(equity), money(change, true) + ' since start', tone(change)],
    ['Profit from finished bets', money(P.realized_pnl, true), 'after ' + money(P.fees_paid) + ' in Kalshi fees', tone(P.realized_pnl)],
    ['Bets won', wonPositions + ' of ' + settledPositions.length, settledPositions.length ? pct(wonPositions / settledPositions.length) + ' win rate' : 'none finished yet', ''],
    ['Open bets', String(openBets), money(P.open_cost) + ' at stake', ''],
    ['Cash available', money(P.cash), 'not tied up in bets', '']
  ];
  $('cards').innerHTML = cards.map(c => '<div class="stat"><div class="k">' + esc(c[0]) + '</div><div class="v ' + c[3] + '">' + esc(c[1]) + '</div><div class="d">' + esc(c[2]) + '</div></div>').join('');

  const versions = M.by_version || {};
  const hasSettled = v => positions.some(p => p.version === v && (p.result === 'W' || p.result === 'L'));
  let rules = hasSettled('v3') ? 'v3' : hasSettled('v2') ? 'v2' : 'v1';

  const verdict = (cls, title, big, text) => '<div class="verdict ' + cls + '"><h3>' + esc(title) + '</h3><div class="big">' + esc(big) + '</div><p>' + esc(text) + '</p></div>';

  function clvSummary(V) {
    const groups = (V.clv || {}).league || {};
    let n = 0; let total = 0;
    Object.values(groups).forEach(g => {
      const mean = num(g.mean) ? g.mean : g.avg;
      if (num(g.n) && num(mean)) { n += g.n; total += g.n * mean; }
    });
    return {n: n, mean: n ? total / n : null};
  }

  function renderVerdicts() {
    document.querySelectorAll('#rules-tabs button').forEach(b => b.classList.toggle('on', b.dataset.rules === rules));
    const V = versions[rules] || {};
    const mine = positions.filter(p => p.version === rules);
    const done = mine.filter(p => p.result === 'W' || p.result === 'L');
    const note = $('rules-note');
    if ((rules === 'v2' || rules === 'v3') && !done.length) {
      note.hidden = false;
      note.textContent = (rules === 'v3' ? 'The v3 rules' : 'The v2 rules') + ' have no finished bets yet. These checks fill in as games end; they need about 50 finished bets to mean much.';
    } else { note.hidden = true; }
    const out = [];
    const mc = V.monte_carlo;
    if (mc && mc.market && num(mc.market.p_ge_realized)) {
      const p = mc.market.p_ge_realized;
      out.push(verdict(p < 0.05 ? 'good' : 'warn', 'Luck test', pct(p) + ' chance it was luck',
        'If Kalshi prices were exactly right, random game results would still give a profit this big ' + pct(p) + ' of the time. Under 5% would suggest real skill.'));
    } else {
      out.push(verdict('', 'Luck test', 'Not enough bets yet', 'Runs once some bets have finished.'));
    }
    const b = V.brier_positions || {};
    if (num(b.value) && num(b.market_value)) {
      const better = b.value < b.market_value;
      const overlap = b.ci95 && b.market_ci95 && b.ci95[0] <= b.market_ci95[1] && b.market_ci95[0] <= b.ci95[1];
      out.push(verdict(overlap ? 'warn' : better ? 'good' : 'bad', 'Better predictions than Kalshi?',
        overlap ? 'No clear difference' : better ? 'Yes' : 'No',
        'Brier score (lower = better forecasts): bot ' + b.value.toFixed(3) + ' vs Kalshi ' + b.market_value.toFixed(3) + ' over ' + b.n + ' bets.' + (overlap ? ' The gap is within the noise.' : '')));
    } else {
      out.push(verdict('', 'Better predictions than Kalshi?', 'Not enough bets yet', "Compares the bot's odds against Kalshi prices once games finish."));
    }
    if (done.length) {
      const top = V.top_three_pnl || 0; const rest = V.other_pnl || 0;
      out.push(verdict(rest >= 0 ? 'good' : 'bad', 'Without the 3 biggest wins', money(rest, true),
        'The 3 best outcomes made ' + money(top, true) + '. Everything else together made ' + money(rest, true) + '.'));
    }
    const c = clvSummary(V);
    if (c.n) {
      out.push(verdict(c.n < 50 ? 'warn' : c.mean > 0 ? 'good' : 'bad', 'Beating the closing price?', signedCents(c.mean) + ' per bet',
        'Average move in Kalshi price between buying and kickoff, over ' + c.n + ' bets. Positive means the market moved our way.' + (c.n < 50 ? ' Too few bets to be evidence yet (need 50).' : '')));
    } else {
      out.push(verdict('', 'Beating the closing price?', 'No data yet', 'Measured from Kalshi prices just before kickoff, after each game.'));
    }
    $('verdicts').innerHTML = out.join('');
    renderEvidence(mine, done);
    renderPositions();
    renderMeasurement(V);
  }
  function meanCi(values) {
    if (!values.length) return null;
    const m = values.reduce((a, b) => a + b, 0) / values.length;
    if (values.length < 2) return {n: values.length, mean: m, ci: null};
    const sd = Math.sqrt(values.reduce((a, b) => a + (b - m) * (b - m), 0) / (values.length - 1));
    const h = 1.96 * sd / Math.sqrt(values.length);
    return {n: values.length, mean: m, ci: [m - h, m + h]};
  }

  function evidenceVerdict(n, ci) {
    if (n < 50) return pill('', 'Not enough yet');
    if (ci && ci[0] > 0) return pill('won', 'Real edge');
    if (ci && ci[1] < 0) return pill('lost', 'Losing to the close');
    return pill('', 'No edge shown');
  }

  function renderEvidence(mine, done) {
    const withClv = mine.filter(p => num(p.clv));
    const meter = (label, n) => '<div class="meter"><div>' + esc(label) + '</div><div class="bar"><span style="width:' + Math.min(100, n / 50 * 100) + '%"></span></div><div><b>' + n + '</b> / 50</div></div>';
    const cents = meanCi(withClv.map(p => p.clv));
    const perDollar = meanCi(withClv.filter(p => num(p.price) && p.price > 0).map(p => p.clv / 100 / p.price));
    const range = (r, f) => r && r.ci ? f(r.ci[0]) + ' to ' + f(r.ci[1]) : '–';
    const per100 = x => (x >= 0 ? '+$' : '−$') + Math.abs(x * 100).toFixed(2);
    const excluded = (Q.clv_exclusions || {})[rules] || {};
    const exclusionNote = '<p class="hint">Excluded from closing-price numbers: ' +
      String(excluded.in_game || 0) + ' bought after kickoff, ' +
      String(excluded.no_commence || 0) + ' with no kickoff time, ' +
      String(excluded.pending || 0) + ' still waiting for a closing price.</p>';
    const rows = [
      ['Per contract (cents)', String(cents ? cents.n : 0), {v: cents ? signedCents(cents.mean) : '–', cls: cents ? tone(cents.mean) : ''}, range(cents, signedCents), cents ? evidenceVerdict(cents.n, cents.ci) : evidenceVerdict(0, null)],
      ['Per $100 bet', String(perDollar ? perDollar.n : 0), {v: perDollar ? per100(perDollar.mean) : '–', cls: perDollar ? tone(perDollar.mean) : ''}, range(perDollar, per100), perDollar ? evidenceVerdict(perDollar.n, perDollar.ci) : evidenceVerdict(0, null)]
    ];
    const windows = (Q.entry_window_clv || {})[rules] || {};
    const windowNames = {'72h+': 'Bought 3+ days before', '24-72h': 'Bought 1–3 days before', '2-24h': 'Bought on game day'};
    const windowRows = Object.keys(windowNames).filter(w => windows[w]).map(w => {
      const g = windows[w]; const n = g.n || 0;
      return [windowNames[w], String(n), {v: signedCents(g.mean_clv), cls: tone(g.mean_clv)}, g.ci95 ? signedCents(g.ci95[0]) + ' to ' + signedCents(g.ci95[1]) : '–', evidenceVerdict(n, g.ci95)];
    });
    const G = rules === 'v3' ? Q.maker_gate : null;
    const gateRows = [];
    let gateHead = '';
    if (G) {
      const makerOn = G.configured === 'maker_first' || (G.configured === 'auto' && G.passed);
      const th = G.thresholds || {};
      const step = (label, have, ok) => [label, have, ok ? pill('won', 'Done') : pill('', 'Not yet')];
      gateRows.push(step('Practice resting orders filled behind the real queue, with a clean closing price', G.queue_n + ' / ' + th.min_queue_fills, G.queue_n >= th.min_queue_fills));
      gateRows.push(step('Those fills beat the close (whole 95% range above 0)', num(G.queue_ci_low) ? signedCents(G.queue_ci_low) + ' to ' + signedCents(G.queue_ci_high) : '–', num(G.queue_ci_low) && G.queue_ci_low > 0));
      gateRows.push(step('Resting orders gain at least as much as normal bets', num(G.queue_mean) ? signedCents(G.queue_mean) + ' vs ' + (num(G.taker_mean) ? signedCents(G.taker_mean) : 'no normal bets yet') : '–', num(G.queue_mean) && (!num(G.taker_mean) || G.queue_mean >= G.taker_mean)));
      const explanation = G.configured === 'taker'
        ? 'Switched off by the PBOT_V3_EXECUTION setting, whatever the checks below say.'
        : G.configured === 'maker_first'
          ? 'Switched on by the PBOT_V3_EXECUTION setting, whatever the checks below say.'
          : G.passed
            ? 'Every check below has passed, so the bot now posts a resting order (one cent above the best bid, or at the bid when the spread is one cent) instead of paying the ask. It switches back by itself if a check stops passing.'
            : 'They switch on by themselves once every check below passes, and switch back off if one stops passing.';
      gateHead = '<p class="hint" style="margin-top:14px"><b>Resting orders: ' + (makerOn ? 'on' : 'off') + '.</b> ' + explanation + '</p>';
    }
    const edgeNames = {'<0': 'Below 0¢', '0-1': '0 to 1¢', '1-2': '1 to 2¢', '2-3': '2 to 3¢', '3-5': '3 to 5¢', '5+': '5¢ and up'};
    const cohortRow = (label, g) => [label, String(g.n || 0), {v: signedCents(g.mean_clv_kalshi_bid), cls: tone(g.mean_clv_kalshi_bid)}, g.ci95 ? signedCents(g.ci95[0]) + ' to ' + signedCents(g.ci95[1]) : '–', evidenceVerdict(g.n || 0, g.ci95)];
    const byEdge = ((Q.clv_by_edge || {}).buckets || []).filter(g => g.rules_version === rules);
    const byWindow = ((Q.clv_by_window || {}).windows || []).filter(g => g.rules_version === rules);
    const edgeRows = byEdge.filter(g => g.league === 'all').map(g => cohortRow(edgeNames[g.edge_bucket] || g.edge_bucket, g));
    const nearWindowRows = byWindow.filter(g => g.league === 'all').map(g => cohortRow(windowNames[g.window] || g.window, g));
    const leagueRows = [
      ...byEdge.filter(g => g.league !== 'all').map(g => [leagueName(g.league), 'Edge ' + (edgeNames[g.edge_bucket] || g.edge_bucket), ...cohortRow('', g).slice(1)]),
      ...byWindow.filter(g => g.league !== 'all').map(g => [leagueName(g.league), windowNames[g.window] || g.window, ...cohortRow('', g).slice(1)])
    ];
    const cohortExcluded = ((Q.clv_by_edge || {}).excluded_by_status || []).filter(e => e.rules_version === rules);
    const cohortNote = cohortExcluded.length ? '<p class="hint">Left out of the near-miss tables: ' + cohortExcluded.map(e => String(e.n) + ' ' + ({in_game: 'bought after kickoff', no_commence: 'with no kickoff time', pending: 'still waiting for a closing price'}[e.clv_status] || e.clv_status)).join(', ') + '.</p>' : '';
    const sharp = Q.clv_single_sharp || {};
    const sharpInterval = sharp.ci95 ? signedCents(sharp.ci95[0]) + ' to ' + signedCents(sharp.ci95[1]) : 'not available yet';
    const sharpVerdict = sharp.verdict === 'supported' ? 'supported' : sharp.verdict === 'rejected' ? 'not supported' : 'too few observations to be evidence';
    const sharpExcluded = (sharp.excluded_by_status || []).map(e => String(e.n) + ' ' + ({in_game: 'after kickoff', no_commence: 'without a kickoff time', pending: 'waiting for a closing price', unclassified: 'not yet classified'}[e.clv_status] || e.clv_status)).join(', ');
    const sharpPanel = rules === 'v3'
      ? '<div class="hint"><h4>Games with only one sharp book (watch only, never bet)</h4><p>This is a separate shadow-only cohort. It never places an order or creates a fill.</p><p>' + String(sharp.n || 0) + ' scored games; mean Kalshi bid CLV ' + (num(sharp.mean_clv_kalshi_bid) ? signedCents(sharp.mean_clv_kalshi_bid) : '–') + '; 95% range ' + sharpInterval + '; mean Kalshi CLV ' + (num(sharp.mean_clv_kalshi) ? signedCents(sharp.mean_clv_kalshi) : '–') + '. Verdict: ' + sharpVerdict + '.</p>' + (sharpExcluded ? '<p>Excluded by status: ' + sharpExcluded + '.</p>' : '') + ((sharp.per_league || []).length ? '<details><summary>Single-sharp results by league</summary><div class="tablewrap"><table id="single-sharp-leagues"></table></div></details>' : '') + '</div>'
      : '';
    const nearMiss = (rules === 'v2' || rules === 'v3')
      ? '<h4 class="evidence-head">Near misses: does a bigger edge beat the close?</h4><p class="hint">Every game the bot priced but skipped because the edge was too small or the game was outside the buying window, plus real bets. Measured against the Kalshi bid 5 minutes before kickoff, the price you could actually sell at. A row counts once it has 50 and the whole 95% range is on one side of zero.</p>' + cohortNote +
        '<div class="tablewrap"><table id="clvedge"></table></div><div class="tablewrap"><table id="clvwindow"></table></div>' +
        (leagueRows.length ? '<details><summary>By league</summary><div class="tablewrap"><table id="clvleague"></table></div></details>' : '')
      : '';
    $('evidence').innerHTML = exclusionNote + meter('Bets with a closing price', withClv.length) + meter('Finished bets', done.length) +
      '<div class="tablewrap"><table id="expected"></table></div>' + (windowRows.length ? '<div class="tablewrap"><table id="windows"></table></div>' : '') + nearMiss +
      sharpPanel + (G ? gateHead + '<div class="tablewrap"><table id="makergate"></table></div>' : '');
    table('expected', 'Expected return if the Kalshi closing price is the true chance, before fees on the way out.', ['Measure', '#Bets', '#Average', '95% range', 'Verdict'], rows, '');
    if (windowRows.length) table('windows', 'When to buy: closing-price gain by how far ahead of the game the bot would have bought (shadow test, no real trades).', ['Window', '#Bets', '#Average', '95% range', 'Verdict'], windowRows, '');
    if (nearMiss) {
      table('clvedge', 'Closing-price gain by the edge the bot saw (cents per contract).', ['Edge after fees', '#Cases', '#Average', '95% range', 'Verdict'], edgeRows, 'No near misses with a closing price yet.');
      table('clvwindow', 'Closing-price gain by how far ahead of the game (near misses and real bets).', ['Window', '#Cases', '#Average', '95% range', 'Verdict'], nearWindowRows, 'No near misses with a closing price yet.');
      if (leagueRows.length) table('clvleague', '', ['League', 'Group', '#Cases', '#Average', '95% range', 'Verdict'], leagueRows, '');
    }
    if (rules === 'v3' && (sharp.per_league || []).length) {
      const sharpLeagueRows = sharp.per_league.map(g => [
        leagueName(g.league),
        String(g.n || 0),
        {v: signedCents(g.mean_clv_kalshi_bid), cls: tone(g.mean_clv_kalshi_bid)},
        g.ci95 ? signedCents(g.ci95[0]) + ' to ' + signedCents(g.ci95[1]) : '–',
        evidenceVerdict(g.n || 0, g.ci95)
      ]);
      table('single-sharp-leagues', 'Single-sharp shadow cohort CLV by league.', ['League', '#Games', '#Mean bid CLV', '95% range', 'Verdict'], sharpLeagueRows, '');
    }
    if (G) table('makergate', 'Checklist for switching on resting (maker) orders. Cents are the average closing-price gain per contract.', ['Check', 'Now', 'Status'], gateRows, '');
  }

  document.querySelectorAll('#rules-tabs button').forEach(b => b.addEventListener('click', () => { rules = b.dataset.rules; renderVerdicts(); }));

  const SOCCER = /^KX(MLS|EPL|LALIGA|SERIEA|BUNDESLIGA|LIGUE1|UCL|UEL|UECL|LIGAMX)/;
  const STRATEGY_NAMES = {sportsbook_arb: 'sportsbook gap', underdog_value: 'underdog value', sportsbook_v2: 'sportsbook v2', sportsbook_v3: 'sportsbook v3'};
  const rulesOf = t => t.rules_version || ((/_v([0-9])$/.exec(t.strategy || '') || [])[1] ? 'v' + /_v([0-9])$/.exec(t.strategy)[1] : 'v1');
  const legName = t => String(t.summary || '').split(' — ')[0].replace(/ +wins?$/i, '').trim();
  const otherTeam = (title, name) => {
    const parts = String(title || '').split(/ +(?:vs[.]?|v|at|@) +/i).map(x => x.trim()).filter(Boolean);
    if (parts.length !== 2) return null;
    const n = name.toLowerCase();
    const hit = parts.map(x => x.toLowerCase().startsWith(n) || n.startsWith(x.toLowerCase()));
    if (hit[0] && !hit[1]) return parts[1];
    if (hit[1] && !hit[0]) return parts[0];
    return null;
  };
  const betText = g => {
    const t = g.t, name = legName(t), ticker = String(t.ticker || ''), soccer = SOCCER.test(ticker);
    const tie = /-TIE$/.test(ticker) || /^(tie|draw)/i.test(name);
    const fight = /^KXUFC/.test(ticker), teamGame = !fight && /GAME-/.test(ticker);
    const other = tie ? null : otherTeam(t.event_title, name);
    const market = String(t.summary || '').split(' — ')[0] || t.ticker;
    const no = t.side === 'no';
    let main, how;
    if (tie) {
      main = no ? 'No draw' : 'Draw';
      how = no ? 'You win if either team is ahead after 90 minutes + stoppage time.' : 'You win if the match is level after 90 minutes + stoppage time.';
    } else if (fight) {
      main = name + (no ? ' not to win the fight' : ' to win the fight');
      how = no ? 'You win if ' + name + ' does not win' + (other ? ' (' + other + ' wins, or no winner)' : '') + '.' : 'You win if ' + name + ' wins the fight.';
    } else if (soccer) {
      main = name + (no ? ' not to win' : ' to win');
      how = no
        ? 'You win if ' + (other ? other + ' wins or it ends in a draw' : name + ' draws or loses') + ' after 90 minutes + stoppage time.'
        : 'You win only if ' + name + ' is ahead after 90 minutes + stoppage time; a draw loses.';
    } else if (teamGame) {
      main = name + (no ? ' not to win' : ' to win');
      how = no ? 'You win if ' + (other || 'the other team') + ' wins (overtime counts).' : 'You win if ' + name + ' wins (overtime counts).';
    } else {
      main = no ? 'NO on “' + market + '”' : 'YES on “' + market + '”';
      how = no ? 'You win if this does not happen.' : 'You win if this happens.';
    }
    return {html: '<div>' + esc(main) + '</div><div class="hint">' + esc(how) + '</div><div class="hint">Kalshi market “' + esc(market) + '”, bought ' + esc(String(t.side || '').toUpperCase()) + '</div>', cls: 'what'};
  };
  const groupOpen = new Map();
  openTrades.forEach(t => {
    const k = t.ticker + '|' + t.side;
    const g = groupOpen.get(k) || {t: t, count: 0, cost: 0, last: t.when, commence: null, rules: [], strategies: [], prices: [], pc: 0, fc: 0, fn: 0};
    g.count += t.count || 0; g.cost += t.cost || 0;
    if (num(t.price)) { g.pc += t.price * (t.count || 0); g.prices.push(Math.round(t.price * 100)); }
    if (num(t.fair)) { g.fc += t.fair * (t.count || 0); g.fn += t.count || 0; }
    g.rules.push(rulesOf(t)); g.strategies.push(t.strategy);
    if (!g.t.event_title && t.event_title) g.t = Object.assign({}, g.t, {event_title: t.event_title});
    if (t.when > g.last) g.last = t.when;
    if (!g.commence && t.commence) g.commence = t.commence;
    groupOpen.set(k, g);
  });
  const kickoffInfo = (iso) => {
    if (!iso) return {start: '–', live: '–', cls: ''};
    const t = new Date(iso), mins = Math.round((t - Date.now()) / 60000);
    const start = t.toLocaleString(undefined, {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});
    if (mins > 0) {
      const h = Math.floor(mins / 60), m = mins % 60;
      return {start, live: 'starts in ' + (h ? h + 'h ' + m + 'm' : m + 'm'), cls: 'warn'};
    }
    const ago = -mins;
    if (ago < 240) {
      const h = Math.floor(ago / 60), m = ago % 60;
      return {start, live: 'live — started ' + (h ? h + 'h ' : '') + m + 'm ago', cls: 'good'};
    }
    return {start, live: 'awaiting result', cls: ''};
  };
  const MONTHS = {JAN: 'Jan', FEB: 'Feb', MAR: 'Mar', APR: 'Apr', MAY: 'May', JUN: 'Jun', JUL: 'Jul', AUG: 'Aug', SEP: 'Sep', OCT: 'Oct', NOV: 'Nov', DEC: 'Dec'};
  const tickerDate = ticker => {
    const m = /^[0-9]{2}([A-Z]{3})([0-9]{2})/.exec(String(ticker || '').split('-')[1] || '');
    return m && MONTHS[m[1]] ? MONTHS[m[1]] + ' ' + Number(m[2]) : null;
  };
  const openRows = [...groupOpen.values()].sort((a, b) => (b.last || '').localeCompare(a.last || '')).map(g => {
    const k = kickoffInfo(g.commence);
    const day = tickerDate(g.t.ticker);
    const starts = g.commence
      ? 'Starts ' + k.start + ' · <span class="' + k.cls + '">' + esc(k.live) + '</span>'
      : (day ? 'Game day ' + esc(day) + ' (kickoff time not recorded)' : 'Kickoff time not recorded');
    const game = g.t.event_title || String(g.t.ticker || '').split('-').slice(0, -1).join('-');
    const rules = [...new Set(g.rules)].join(', ');
    const strategies = [...new Set(g.strategies)].map(s => STRATEGY_NAMES[s] || s).join(' + ');
    const fills = g.strategies.length;
    const avgPrice = g.count ? g.pc / g.count : g.t.price, avgFair = g.fn ? g.fc / g.fn : g.t.fair;
    const mixed = new Set(g.prices).size > 1;
    return [
      {html: '<div class="hint">' + esc(league(g.t.ticker)) + '</div><div>' + esc(game) + '</div><div class="hint">' + starts + '</div>', cls: 'what'},
      betText(g),
      {html: esc(String(g.count)) + ' × ' + (mixed ? 'avg ' : '') + esc(cents(avgPrice)) + '<div class="hint">= ' + esc(money(g.cost)) + ' cost' + (mixed ? ' (bought at ' + esc([...new Set(g.prices)].sort((x, y) => x - y).join('¢, ') + '¢') + ')' : '') + '</div>', cls: 'num'},
      {html: 'Kalshi ' + esc(pct(avgPrice)) + '<div class="hint">bot ' + esc(pct(avgFair)) + '</div>'},
      {html: '<span class="good">' + esc(money(g.count - g.cost, true)) + '</span><div class="hint">get back ' + esc(money(g.count)) + '</div>', cls: 'num'},
      {v: money(-g.cost), cls: 'bad num'},
      {html: esc(when(g.last)) + '<div class="hint">' + esc(rules === 'v1' ? 'old v1 rules' : rules + ' rules') + (strategies ? ': ' + esc(strategies) : '') + (fills > 1 ? ' (' + fills + ' buys)' : '') + '</div>'}
    ];
  });
  table('open', '', ['Game', 'Your bet', 'Contracts × price', 'Chance of winning', 'If it wins', 'If it loses', 'Placed'], openRows, 'No open bets.');

  const recentRows = settled.slice().sort((a, b) => (b.settled_at || b.when || '').localeCompare(a.settled_at || a.when || '')).slice(0, 12).map(t => [
    t.pnl > 0 ? pill('won', 'Won') : pill('lost', 'Lost'),
    {v: String(t.summary || '').split(' — ')[0] + (t.side === 'no' ? ' (NO)' : ''), cls: 'what'},
    {v: money(t.pnl, true), cls: tone(t.pnl)}
  ]);
  table('recent', '', ['Result', 'Bet', '#Profit'], recentRows, 'No finished bets yet.');

  const runs = D.runs || [];
  (function drawEquity() {
    const svg = $('equity');
    const pts = runs.filter(r => num(r.equity));
    if (pts.length < 2) { svg.outerHTML = '<div class="empty">Not enough runs to chart yet.</div>'; return; }
    const W = 600, H = 200, pad = 34;
    const ys = pts.map(r => r.equity).concat([P.starting_cash || pts[0].equity]);
    const lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
    const x = i => pad + (W - pad - 8) * i / (pts.length - 1);
    const y = v => 10 + (H - 30) * (1 - (v - lo) / span);
    const line = pts.map((r, i) => x(i).toFixed(1) + ',' + y(r.equity).toFixed(1)).join(' ');
    const last = pts[pts.length - 1].equity;
    const color = last >= (P.starting_cash || 0) ? '#12875b' : '#c4321f';
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    svg.innerHTML = '<line x1="' + pad + '" x2="' + (W - 8) + '" y1="' + y(P.starting_cash || 0) + '" y2="' + y(P.starting_cash || 0) + '" stroke="#98a2b3" stroke-dasharray="4 4"/>' +
      '<polyline fill="none" stroke="' + color + '" stroke-width="2.5" points="' + line + '"/>' +
      '<text x="2" y="16" font-size="11" fill="#667085">' + money(hi) + '</text>' +
      '<text x="2" y="' + (H - 18) + '" font-size="11" fill="#667085">' + money(lo) + '</text>' +
      '<text x="' + pad + '" y="' + (H - 2) + '" font-size="11" fill="#667085">' + esc(when(pts[0].when)) + '</text>' +
      '<text x="' + (W - 8) + '" y="' + (H - 2) + '" font-size="11" fill="#667085" text-anchor="end">' + esc(when(pts[pts.length - 1].when)) + '</text>';
    const r = runs[runs.length - 1];
    $('last-run').textContent = 'Last run ' + when(r.when) + ': looked at ' + r.scanned + ' markets, found ' + r.signals + ' possible bets, placed ' + r.filled + '.';
  })();

  function renderPositions() {
    const rows = positions.filter(p => p.version === rules).map(p => [
      p.result === 'W' ? pill('won', 'Won') : p.result === 'L' ? pill('lost', 'Lost') : pill('open', 'Open'),
      {v: String(p.summary || '').replace(/ in KX[A-Z0-9-]+$/, ''), cls: 'what'},
      {v: league(p.event)},
      {v: cents(p.price)},
      {v: pct(p.fair)},
      {v: String(Math.round(p.contracts || 0))},
      p.result === 'W' || p.result === 'L' ? {v: money(p.pnl, true), cls: tone(p.pnl)} : {v: '–'},
      {v: signedCents(p.clv)}
    ]);
    table('positions', 'One row per game outcome. Buying "Team A wins" and "Team B loses" counts as one bet.', ['Result', 'Bet', 'League', '#Avg price', '#Bot chance', '#Contracts', '#Profit', '#Price move to kickoff'], rows, 'No bets under these rules yet.');
  }

  function renderMeasurement(V) {
    const cal = Object.entries(V.calibration || {}).sort((a, b) => parseInt(a[0]) - parseInt(b[0])).map(([k, c]) => [
      k, String(c.n), (c.expected_wins || 0).toFixed(1), String(c.wins), pct(c.predicted_win_rate), pct(c.observed_win_rate)
    ]);
    table('calibration', 'Calibration by ten-cent bucket: when the bot says 30%, does it win about 30% of the time?', ['Bot chance', '#Bets', '#Expected wins', '#Actual wins', '#Predicted rate', '#Actual rate'], cal);
    const bRow = (label, b) => [label, String(b.n || 0), num(b.value) ? b.value.toFixed(4) : '–', b.ci95 ? b.ci95.map(x => x.toFixed(3)).join(' to ') : '–', num(b.market_value) ? b.market_value.toFixed(4) : '–', b.market_ci95 ? b.market_ci95.map(x => x.toFixed(3)).join(' to ') : '–'];
    table('brier', 'Brier scores use 2,000 game-bootstrap resamples for the 95% ranges. Lower is better.', ['Counted by', '#Bets', '#Bot Brier', 'Bot 95% CI', '#Market Brier', 'Market 95% CI'], [bRow('Each fill', V.brier_fills || {}), bRow('Each position', V.brier_positions || {})]);
    const mc = V.monte_carlo;
    const mcRows = mc ? [['Kalshi prices', mc.market], ['Bot fair values', mc.bot_fair]].filter(r => r[1]).map(r => [r[0], String(mc.runs), pct(r[1].p_ge_realized), money(r[1].mean_pnl, true)]) : [];
    table('montecarlo', 'Monte Carlo estimates the chance of a result at least this good if the given probabilities were true (games simulated together).', ['If the true odds were', '#Runs', '#P(≥ realized)', '#Mean simulated P&L'], mcRows);
    const total = (V.top_three_pnl || 0) + (V.other_pnl || 0);
    table('concentration', 'Settled position P&L with all outcomes, the top 3, and everything else.', ['Slice', '#P&L'], [['All outcomes', {v: money(total, true), cls: tone(total)}], ['Top 3 outcomes', {v: money(V.top_three_pnl, true), cls: tone(V.top_three_pnl)}], ['Excluding top 3', {v: money(V.other_pnl, true), cls: tone(V.other_pnl)}]]);
    const clv = V.clv || {};
    const parts = [['league', 'By league'], ['window', 'By how early we bought'], ['price_band', 'By price']];
    $('clv').innerHTML = parts.map(p => '<div class="tablewrap"><table id="clv-' + p[0] + '"></table></div>').join('');
    parts.forEach(p => {
      const rows = Object.entries(clv[p[0]] || {}).map(([k, g]) => [p[0] === 'league' ? league(k) : k, String(g.n || 0), signedCents(num(g.mean) ? g.mean : g.avg), signedCents(g.median), g.too_few_to_be_evidence || (g.n || 0) < 50 ? 'too few to be evidence' : '']);
      table('clv-' + p[0], p[1] + ': Kalshi price at kickoff minus our price, in cents.', ['Group', '#Bets', '#Average', '#Median', 'Note'], rows, 'No closing prices recorded yet.');
    });
  }

  const blockNames = {lane_league_disabled: 'Underdog: league switched off', lane_no_kickoff: 'Underdog: no kickoff time', lane_entry_window: 'Underdog: too close to kickoff', lane_mapping: 'Underdog: team match not exact', lane_big_edge: 'Underdog: edge suspiciously large', lane_held: 'Underdog: already bet this game', lane_resting: 'Underdog: order already waiting', lane_fee: 'Underdog: fee unknown', lane_budget: 'Underdog: budget for these bets is full', lane_cash: 'Underdog: not enough cash', net_edge: 'Edge too small after fees', price_floor: 'Price under 10¢', price_ceiling: 'Price over 90¢', longshot_edge: 'Longshot without enough edge', big_edge: 'Edge suspiciously large', duplicate_position: 'Already have this bet', mapping_failed: 'Team name not recognised', mapping_mismatch: 'Odds matched to the wrong team', entry_window: 'Too close to the game', wide_spread: 'Bid/ask spread too wide', min_books: 'Too few sportsbooks quoting', book_spread: 'Sportsbooks disagree', sharp_lane_measure_only: 'Sharp lane: measure-only feed', sharp_lane_league_disabled: 'Sharp lane: league switched off', sharp_lane_band: 'Sharp lane: price outside the bands', sharp_lane_edge: 'Sharp lane: edge too small', sharp_lane_game: 'Sharp lane: other side of the game has more edge', sharp_lane_daily_stop: 'Sharp lane: paused for the day', sharp_lane_v3_held: 'Sharp lane: v3 already in this game', sharp_lane_held: 'Sharp lane: already bet this game', sharp_lane_resting: 'Sharp lane: order already waiting', sharp_lane_size: 'Sharp lane: stake buys no contract', sharp_lane_kickoff: 'Sharp lane: too close to kickoff', sharp_lane_fee: 'Sharp lane: fee unknown', sharp_lane_budget: 'Sharp lane: budget for these bets is full', sharp_lane_cash: 'Sharp lane: not enough cash'};
  const blockLabel = r => { const base = String(r).split(':')[0]; return (blockNames[r] || blockNames[base] || (base === 'in_play' ? 'Game already started' : r)); };
  table('blocks', 'Block reasons show the last seven days and all time.', ['Reason', 'Code', '#Last 7 days', '#All time'], (Q.blocks || []).map(b => [blockLabel(b.reason), {v: b.reason, cls: 'why'}, String(b['7d'] || 0), String(b.all || 0)]), 'No bets blocked yet.');
  table('quality', 'Data quality and Odds API usage.', ['Check', '#Value'], [
    ['Odds API credits used this month', Q.odds_used == null ? 'unknown' : String(Q.odds_used)],
    ['Odds API credits left', Q.odds_remaining == null ? 'unknown' : String(Q.odds_remaining)],
    ['Big edges sent for review', String(Q.edge_reviews || 0)],
    ['Bets cut down for thin order books (all time)', String(Q.depth_limited_all_time || 0)],
    ['Team-name mapping failures (all time)', String(Q.mapping_failures_all_time || 0)]
  ]);
  const mp = Q.maker_shadow_pnl || {}; const mcv = Q.maker_shadow_clv || {};
  const makerRows = Object.entries(Q.maker_shadow || {}).map(([k, v]) => [k, String(v)]);
  makerRows.push(['Settled shadow P&L (' + (mp.n || 0) + ' bets)', money(mp.value, true) + (mp.too_few_to_be_evidence ? ' · too few to be evidence' : '')]);
  makerRows.push(['Shadow price move to kickoff (' + (mcv.n || 0) + ' bets)', signedCents(mcv.mean)]);
  table('maker', 'Maker-shadow counts by status: pretend limit orders resting one cent better than the ask.', ['Status', '#Count'], makerRows);
  table('shadow', 'Shadow decisions by entry window: what each rule set would have bought, without trading.', ['Window', 'Rules', '#Decisions', '#Would trade'], (Q.shadow_decisions || []).map(s => [s.window, s.version, String(s.n), String(s.would_trade || 0)]));
  const ud = Q.underdog_lane || {}; const udLane = ud.lane || {}; const udInstant = ud.instant || {}; const udOrders = ud.orders || {};
  const udRow = (label, b) => [label, String(b.bets || 0), String(b.open || 0), (b.settled || 0) ? String(b.wins || 0) + ' of ' + String(b.settled) : '–', {v: (b.settled || 0) ? money(b.pnl, true) : '–', cls: (b.settled || 0) ? tone(b.pnl) : 'muted'}, signedCents(b.clv_mean) + ((b.clv_n || 0) ? ' (' + b.clv_n + ')' : '')];
  table('underdog', 'Underdog value picks: sides priced 10¢ to 25¢ that the sportsbook average rates above the Kalshi price. Both rows are the same picks. The first is the real paper book; the second assumes every resting order filled at once, which is how October was booked, and never moves cash.', ['Book', '#Bets', '#Open', '#Won', '#Profit', '#Avg price move'], [
    udRow(ud.mode === 'shadow' ? 'Resting orders, no cash since the switch (fill only when the market reaches the order)' : 'Real paper bets (fill only when the market reaches the order)', udLane),
    udRow('Same picks if every order had filled at once', udInstant)
  ]);
  const udPlaced = Object.values(udOrders).reduce((a, b) => a + b, 0);
  if (ud.mode === 'shadow') $('underdogsummary').textContent = 'Underdog bets (sides priced 10¢ to 25¢): comparison only, no cash';
  $('underdognote').textContent = (ud.mode === 'paper' ? 'Underdog bets are on.' : ud.mode === 'shadow' ? 'Comparison only, no cash: picks, resting orders and fills are tracked and graded, but nothing moves cash or counts toward profit.' : 'Underdog bets are off (shadow only).') + ' Resting orders so far: ' + udPlaced + ' placed, ' + (udOrders.filled || 0) + ' filled, ' + (udOrders.open || 0) + ' waiting, ' + (udOrders.expired || 0) + ' expired, ' + (udOrders.cancelled || 0) + ' pulled. Bought straight at the ask: ' + (ud.bought_at_ask || 0) + '.' + (ud.halted ? ' Paused for today: ' + ud.halted + '.' : '');
  const sl = Q.sharp_lane || {}; const slBands = sl.bands || {}; const slOrders = sl.orders || {};
  table('sharplane', 'Sharp lane: sides the sharp books (Pinnacle, Circa, BetOnline) rate above the Kalshi mid, bought as real paper bets. Longshot is 10¢ to 25¢, main is above 25¢ up to 90¢. The last row books the first pick of each game as if it had filled at once, and never moves cash.', ['Book', '#Bets', '#Open', '#Won', '#Profit', '#Avg price move'], [
    udRow('Longshot band (10¢ to 25¢)', slBands.longshot || {}),
    udRow('Main band (above 25¢)', slBands.main || {}),
    udRow('First pick of each game if filled at once (no cash)', sl.instant || {})
  ]);
  $('sharplanenote').textContent = (sl.mode === 'paper' ? 'Sharp lane is on (bands: ' + (sl.bands_on || []).join(', ') + ').' : 'Sharp lane is off.') + ' Resting orders so far: ' + (sl.placed || 0) + ' placed, ' + (slOrders.filled || 0) + ' filled, ' + (slOrders.open || 0) + ' waiting, ' + (slOrders.expired || 0) + ' expired, ' + (slOrders.cancelled || 0) + ' pulled' + (sl.fill_rate == null ? '' : ' (fill rate ' + Math.round(sl.fill_rate * 100) + '% of finished orders)') + '. Bought straight at the ask: ' + (sl.bought_at_ask || 0) + '.' + (sl.halted ? ' Paused for today: ' + sl.halted + '.' : '');
  const rd = Q.exp_road_dog || {}; const lm = Q.line_move_follower || {};
  table('experiments', 'Line-move follower is shadow-only; no trading until at least 50 observations. Road-dog experiment evaluation at 50 and 100 positions; rankings and neutral-site data are absent.', ['Experiment', '#Count', '#Profit', '#Avg price move'], [
    ['Line-move follower (shadow)', String(lm.observations || 0) + ' seen, ' + String(lm.would_trade || 0) + ' would trade', '–', signedCents(lm.settled_clv_mean)],
    ['Road underdogs (small stakes)', String(rd.positions || 0) + ' bets', money(rd.pnl, true), signedCents(rd.clv_mean)]
  ]);
  table('byleague', 'Fill-level results by league, all rules versions.', ['League', '#Finished fills', '#Won', '#Profit', '#Fees', '#Open'], (D.by_league || []).map(l => [league(l.league), String(l.settled_count), String(l.wins), {v: money(l.realized_pnl, true), cls: tone(l.realized_pnl)}, money(l.fees_paid), String(l.open_positions)]));

  const preds = (D.predictions || []).slice().sort((a, b) => (b.when || '').localeCompare(a.when || ''));
  function renderPreds() {
    const q = $('q').value.trim().toLowerCase();
    const rows = preds.filter(p => !q || (p.summary + ' ' + p.ticker + ' ' + league(p.ticker)).toLowerCase().includes(q)).slice(0, 200).map(p => [
      {v: when(p.when)},
      p.traded ? pill('open', 'Bought') : pill('skip', 'Skipped'),
      {v: p.summary, cls: 'what'},
      {v: (num(p.edge) ? signedCents(p.edge * 100) : '–')},
      {v: p.why, cls: 'why'}
    ]);
    table('predictions', 'Newest first, up to 200 rows.', ['When', 'Action', 'What', '#Edge', 'Why'], rows, 'Nothing matches.');
  }
  const injuryRows = (rows) => rows.map(r => [leagueName(r.sport), r.bucket, String(r.n || 0), {v: signedCents(num(r.mean_clv) ? r.mean_clv : null), cls: tone(r.mean_clv)}, {v: signedCents(num(r.mean_pnl) ? r.mean_pnl * 100 : null), cls: tone(r.mean_pnl)}, num(r.win_rate) ? (r.win_rate * 100).toFixed(0) + '%' : '–']);
  const headsInj = ['League', 'Injury flag', 'Bets', 'Mean CLV', 'Mean P&L per bet', 'Win rate'];
  table('injuries', 'Settled bets with a closing-line value, by whether a key-position injury landed between entry and kickoff (ESPN).', headsInj, injuryRows((D.injuries || {}).espn || []), 'No settled bets with a CLV value yet.');
  table('injuriesproxy', 'College football proxy: consensus line moved 4¢+ against our side before kickoff (not real injury data).', headsInj, injuryRows((D.injuries || {}).proxy || []), 'No settled college-football bets with a CLV value yet.');
  table('injuriesgate', 'Bets the injury gate would have blocked (it ran in log mode, so they still traded) vs the rest.', headsInj, injuryRows((D.injuries || {}).gate || []), 'No settled bets with a CLV value yet.');
  const C = D.cadence || {};
  const G = D.credit_gaps || {};
  table('creditgaps', 'Newest first. Lost this month: ' + (G.month_total || 0) + ' credits.', ['When (UTC)', 'API used', 'Ledger saw', 'Lost'], (G.rows || []).map(r => [String(r.at || '').slice(0, 16).replace('T', ' '), String(r.api_used), String(r.ledger_used), String(r.lost)]), 'No lost credits this month.');
  table('cadence', 'Newest first. Pulled this month so far: ' + (C.month_pulled || 0) + ' of ~500 credits.', ['Day', 'Mode', 'Weight', 'Dyn', 'Blended', 'Budget', 'Pulled', 'Feeds'], (C.rows || []).map(r => [r.day, r.mode || '', r.static_w != null ? Number(r.static_w).toFixed(2) : '–', r.dyn_count != null ? String(r.dyn_count) : '–', r.blended_w != null ? Number(r.blended_w).toFixed(2) : '–', r.budget != null ? Number(r.budget).toFixed(1) : '–', String(r.pulled || 0), JSON.parse(r.feeds || '[]').join(', ')]), 'No cadence days recorded yet.');
  const R = D.clv_report || {cohorts: {}};
  const verdictPill = v => v === 'supported' ? pill('won', 'Supported') : v === 'rejected' ? pill('lost', 'Rejected') : pill('', 'Open');
  const ciText = g => g && g.ci95 ? signedCents(g.ci95[0]) + ' to ' + signedCents(g.ci95[1]) : '–';
  const groupNames = {window: 'Window', price_band: 'Price', sport: 'Series', edge_bucket: 'Edge'};
  function renderClvReport() {
    const name = $('clvr-cohort').value;
    const cohort = (R.cohorts || {})[name];
    if (!cohort) { table('clvreport', '', ['Group'], [], 'No CLV report yet.'); table('clvdose', '', ['Fair − mid'], [], ''); return; }
    const mid = cohort.metrics.clv_kalshi || {};
    const bid = cohort.metrics.clv_kalshi_bid || {};
    const sharp = cohort.metrics.clv_sharp_close || {};
    const poly = cohort.metrics.clv_polymarket || {};
    const groups = [['All', 'all', null]];
    Object.keys(mid).filter(k => k !== 'all').forEach(k => Object.keys(mid[k] || {}).forEach(g => groups.push([(groupNames[k.replace('by_', '')] || k) + ' ' + g, k, g])));
    const pick = (m, k, g) => k === 'all' ? m.all : (m[k] || {})[g];
    const rows = groups.map(([label, k, g]) => {
      const a = pick(mid, k, g) || {}, b = pick(bid, k, g) || {}, c = pick(sharp, k, g) || {}, d = pick(poly, k, g) || {};
      return [label, String(a.n || 0), String(a.games || 0), {v: signedCents(a.mean), cls: tone(a.mean)}, {v: signedCents(a.mean_net), cls: tone(a.mean_net)}, ciText(a), num(a.beat_close) ? pct(a.beat_close) : '–', verdictPill(a.verdict), {v: signedCents(b.mean_net), cls: tone(b.mean_net)}, verdictPill(b.verdict), String(c.n || 0), {v: signedCents(c.mean_net), cls: tone(c.mean_net)}, verdictPill(c.verdict), String(d.n || 0), {v: signedCents(d.mean), cls: tone(d.mean)}];
    });
    if (cohort.all_rows) {
      const a = cohort.all_rows;
      rows.push(['All rows, both sides (equals minus half the spread by construction)', String(a.n || 0), String(a.games || 0), {v: signedCents(a.mean), cls: tone(a.mean)}, {v: signedCents(a.mean_net), cls: tone(a.mean_net)}, ciText(a), num(a.beat_close) ? pct(a.beat_close) : '–', '', '', '', '', '', '', '', '']);
    }
    const head = cohort.headline ? ' Headline: ' + cohort.headline + '.' : '';
    table('clvreport', cohort.label + ' (' + String(cohort.rows || 0) + ' rows, ' + String(cohort.games || 0) + ' games).' + head, ['Group', '#Rows', '#Games', '#Vs mid', '#Net of fee', 'Net 95% range (by game)', '#Beat close', 'Verdict', '#Bid, net', 'Bid verdict', '#Sharp rows', '#Sharp, net', 'Sharp verdict', '#Polymarket rows', '#Vs Polymarket'], rows, 'No scored rows yet.');
    const dose = cohort.dose_response || [];
    table('clvdose', dose.length ? 'Dose-response: both sides bucketed by how far the model fair was above the Kalshi mid (cents). Move is the mid-to-mid change to 5 minutes before kickoff; a real edge shows move rising with fair − mid.' : '', ['Fair − mid', '#Rows', '#Games', '#Mid move', '#Vs mid', '#Net of fee', 'Net 95% range', 'Verdict'], dose.map(b => [b.bucket, String(b.n || 0), String(b.games || 0), {v: signedCents(b.mean_move), cls: tone(b.mean_move)}, {v: signedCents(b.mean), cls: tone(b.mean)}, {v: signedCents(b.mean_net), cls: tone(b.mean_net)}, ciText(b), verdictPill(b.verdict)]), dose.length ? 'No rows.' : '');
  }
  $('clvr-cohort').innerHTML = Object.entries(R.cohorts || {}).map(([k, c]) => '<option value="' + esc(k) + '">' + esc(c.label) + '</option>').join('');
  $('clvr-cohort').addEventListener('change', renderClvReport);
  renderClvReport();
  $('q').addEventListener('input', renderPreds);
  renderPreds();
  // v5 Phase 8.1: measurement health.
  const H = D.v5 || {};
  const PM = H.pnl_vs_model || {};
  const fillsAll = (((R.cohorts || {}).fills || {}).metrics || {}).clv_kalshi || {};
  const beat = (fillsAll.all || {});
  const v5cards = [
    ['Model-expected profit', money(PM.expected, true), 'sum of (fair − price) × contracts − fee over ' + (PM.n || 0) + ' finished bets', tone(PM.expected)],
    ['Realized profit', money(PM.realized, true), 'the same ' + (PM.n || 0) + ' bets, recomputed per bet', tone(PM.realized)],
    ['Realized minus expected', money(PM.gap, true), num(PM.gap_in_sd) ? 'variance: ' + PM.gap_in_sd.toFixed(1) + ' model SDs (SD ' + money(PM.model_sd) + '). Not evidence.' : 'variance, not evidence', ''],
    ['Bets beating the close', num(beat.beat_close) ? pct(beat.beat_close) : '–', (beat.n || 0) + ' paper bets with a clean Kalshi closing price', '']
  ];
  $('v5cards').innerHTML = v5cards.map(c => '<div class="stat"><div class="k">' + esc(c[0]) + '</div><div class="v ' + c[3] + '">' + esc(c[1]) + '</div><div class="d">' + esc(c[2]) + '</div></div>').join('');
  table('v5clv', 'Closing-price gain by cohort, cents per contract (the pbot clv-report table; details by window, price, series and edge are under Details). Near-miss cohorts: favoured side only. Verdicts: 30+ games and the game-clustered 95% range of the gain after fees clear of zero.', ['Cohort', '#Scored', '#Games', '#Vs Kalshi mid', '#Net of fee', 'Net 95% range (by game)', '#Beat close', 'Verdict', '#Bid, net', 'Bid verdict', '#Sharp rows', '#Sharp, net', 'Sharp verdict'], Object.values(R.cohorts || {}).map(c => {
    const a = (c.metrics.clv_kalshi || {}).all || {}, b = (c.metrics.clv_kalshi_bid || {}).all || {}, s = (c.metrics.clv_sharp_close || {}).all || {};
    return [c.label + (c.headline ? ' (favoured side)' : ''), String(a.n || 0), String(a.games || 0), {v: signedCents(a.mean), cls: tone(a.mean)}, {v: signedCents(a.mean_net), cls: tone(a.mean_net)}, ciText(a), num(a.beat_close) ? pct(a.beat_close) : '–', verdictPill(a.verdict), {v: signedCents(b.mean_net), cls: tone(b.mean_net)}, verdictPill(b.verdict), String(s.n || 0), {v: signedCents(s.mean_net), cls: tone(s.mean_net)}, verdictPill(s.verdict)];
  }), 'No CLV report yet.');
  const ruleNames = {queue: 'Queue model (behind resting size, from the trade tape)', trade_through: 'Trade-through (price traded past ours)', optimistic: 'Optimistic (price touched ours)'};
  table('v5maker', 'Each rule decides whether a practice resting order would have filled. Drift is the Kalshi price at 5 minutes before kickoff minus our fill price, in cents: negative drift after fills means the fills were adverse.', ['Fill rule', '#Scored', '#Filled', '#Fill rate', '#Drift to close (mid)', '#Drift to close (bid)', '#Settled P&L'], ['queue', 'trade_through', 'optimistic'].map(k => {
    const r = (Q.maker_shadow_scoring || {})[k] || {};
    return [ruleNames[k], String(r.scored || 0), String(r.filled || 0), num(r.fill_rate) ? pct(r.fill_rate) : '–', {v: signedCents(r.mean_clv) + ' (' + (r.clv_count || 0) + ')', cls: tone(r.mean_clv)}, {v: signedCents(r.mean_exit_clv) + ' (' + (r.exit_clv_count || 0) + ')', cls: tone(r.mean_exit_clv)}, money(r.pnl, true)];
  }), 'No scored practice orders yet.');
  const ago = m => !num(m) ? 'never' : m < 90 ? Math.round(m) + ' min' : m < 2880 ? (m / 60).toFixed(1) + ' h' : (m / 1440).toFixed(1) + ' days';
  table('v5fresh', 'Age is measured when this page was built. Book lag is how long before our pull the newest sportsbook update was made (odds feeds only, last 7 days).', ['Feed', 'Newest data', '#Age', '#Book lag median', '#Book lag p90', '#Pulls (7d)'], (H.freshness || []).map(f => [f.feed, when(f.latest), {v: ago(f.age_min), cls: num(f.age_min) && f.age_min > 90 ? 'bad' : ''}, num(f.book_age_p50_min) ? f.book_age_p50_min.toFixed(1) + ' min' : '–', num(f.book_age_p90_min) ? f.book_age_p90_min.toFixed(1) + ' min' : '–', f.book_age_n ? String(f.book_age_n) : '–']), 'No data pulled yet.');
  table('v5runs', 'UTC days, newest first. Slots are the :17 and :47 runs (one per half hour); triggered runs are pull-plan and line-move runs on top of those. Today counts only the slots already due.', ['Day', '#Slots ran', '#Scheduled', '#Share', '#Triggered runs', '#All runs'], (H.runs_per_day || []).map(r => [r.day, String(r.slots_ran), String(r.scheduled), {v: r.scheduled ? pct(r.slots_ran / r.scheduled) : '–', cls: r.scheduled && r.slots_ran / r.scheduled < 0.9 ? 'bad' : 'good'}, String(r.triggered), String(r.runs)]), 'No runs recorded in the last 14 days.');
  const rejDays = [...new Set((H.rejections || []).map(r => r.day))];
  const rejByReason = {};
  (H.rejections || []).forEach(r => { (rejByReason[r.reason] = rejByReason[r.reason] || {})[r.day] = r.n; });
  const rejRows = Object.entries(rejByReason).map(([reason, byDay]) => [reason, Object.values(byDay).reduce((a, b) => a + b, 0), byDay]).sort((a, b) => b[1] - a[1]);
  table('v5reject', 'Gate rejections (the blocks table) in the last 7 days, all strategies, by UTC day.', ['Reason', 'Code', '#7 days'].concat(rejDays.map(d => '#' + d.slice(5))), rejRows.map(([reason, total, byDay]) => [blockLabel(reason), {v: reason, cls: 'why'}, String(total)].concat(rejDays.map(d => String(byDay[d] || 0)))), 'No rejections in the last 7 days.');
  renderVerdicts();
})();
__FRONT_JS__
</script>
</body>
</html>
"""
