"""Fake books (`pbot books-report`): what other ways of trading the same data would have
earned. Measurement only: nothing here places, sells or books anything.

Every number is cents per contract, with rows, games and a game-clustered 95% interval
(`clv_report.clustered_mean`), judged by the clv-report rule (`clv_report.verdict`: at
least 30 games, and the whole interval above zero before a book is called profitable).
Fees come from `fees.py` through clv-report's per-series schedule; a sale that hits the
bid pays the taker fee at the sale price.

Books:
1. Kickoff cash-out (also the round-trip book): every row of every clv-report cohort
   (fills, practice resting orders filled under the queue model, near misses with a
   clean close, ...) sold at the side's bid 5 minutes before kickoff:
   clv_kalshi_bid - entry fee - exit fee. Where the market's result is known,
   hold-to-the-end on the same rows is shown beside it.
2. Kickoff entry: both sides of every market with a T-5 quote in closing_quotes, bought
   at the ask, graded by the final result after the taker fee.
3. Calibration: the Kalshi mid at T-5, and the sharp close under each devig method,
   against the result (by 10c band, and Brier scores).
"""

from __future__ import annotations

import html
import json
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from prediction_bot.clv_report import (
    COHORTS,
    MIN_GAMES,
    Cohort,
    _fee_schedule,
    _Schedule,
    clustered_mean,
    event_of,
    fee_cents,
    verdict,
)
from prediction_bot.fees import FeeStyle
from prediction_bot.results import results_map


def paths_books(
    conn: sqlite3.Connection,
    results: dict[str, str],
    quotes: dict[str, tuple[Decimal, Decimal, datetime]],
    schedule: _Schedule,
) -> dict[str, Any]:
    from prediction_bot import price_paths

    return price_paths.paths_books(conn, results, quotes, schedule)


GAP_BUCKETS = ("<0", "0-1c", "1-2c", "2-3c", "3c+", "unknown")
BANDS = tuple(f"{lo}-{lo + 10}c" for lo in range(0, 100, 10))
# clv.SHARP_CLOSE_METHODS keys -> the names shown (multiplicative = proportional).
METHODS = {"power": "power", "shin": "Shin", "multiplicative": "proportional"}
KICKOFF_T_MINUS = 5

RULE = (
    f"Cents per contract. Profitable only with {MIN_GAMES}+ games and the whole "
    "game-clustered 95% interval above zero; losing with the whole interval below zero; "
    "otherwise no verdict."
)


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _parse(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def gap_bucket(gap_cents: float | None) -> str:
    """Sharp gap (fair minus Kalshi mid, cents) bucket."""
    if gap_cents is None:
        return "unknown"
    if gap_cents < 0:
        return "<0"
    for upper, label in ((1.0, "0-1c"), (2.0, "1-2c"), (3.0, "2-3c")):
        if gap_cents < upper:
            return label
    return "3c+"


def band10(price: Decimal | float) -> str:
    """10c-wide price band: 0-10c ... 90-100c."""
    index = min(max(int(float(price) * 10), 0), 9)
    return BANDS[index]


def verdict_label(word: str, games: int) -> str:
    if word == "supported":
        return "profitable"
    if word == "rejected":
        return "losing"
    if games < MIN_GAMES:
        return f"too early ({games} of {MIN_GAMES} games)"
    return "no verdict (interval spans zero)"


def stats(values: Sequence[float], events: Sequence[str]) -> dict[str, Any]:
    """Rows, games, mean, game-clustered 95% interval, share above zero, verdict."""
    clustered = clustered_mean(values, events)
    games = len(set(events))
    word = verdict(games, clustered["ci95"])
    return {
        "rows": len(values),
        "games": games,
        "mean": clustered["mean"],
        "ci95": clustered["ci95"],
        "up": (sum(1 for v in values if v > 0) / len(values)) if values else None,
        "verdict": word,
        "label": verdict_label(word, games),
    }


# ------------------------------------------------------------- 1. kickoff cash-out


def _expr(present: set[str], *names: str) -> str:
    found = [n for n in names if n in present]
    if not found:
        return "NULL"
    return found[0] if len(found) == 1 else f"COALESCE({','.join(found)})"


def _cohort_rows(
    conn: sqlite3.Connection, cohort: Cohort, schedule: _Schedule
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for table, where in ((cohort.table, cohort.where), *cohort.also):
        present = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
        cols = ",".join(
            (
                "ticker",
                "side",
                "price",
                _expr(present, "fair", "fair_prob"),
                _expr(present, "mid"),
                _expr(present, "clv_kalshi_bid"),
                _expr(present, "tags"),
            )
        )
        for ticker, side, raw_price, raw_fair, raw_mid, raw_bid, raw_tags in conn.execute(
            f"SELECT {cols} FROM {table} WHERE {where}"
        ):
            price, clv_bid = _dec(raw_price), _dec(raw_bid)
            if price is None or clv_bid is None:
                continue
            tags = set(str(raw_tags or "").split(","))
            style: FeeStyle = cohort.fee_style
            if cohort.fee_from_tags:
                style = "taker" if "taker" in tags else "maker" if "maker" in tags else style
            fee_in = fee_cents(str(ticker), price, style, schedule)
            sale = price + clv_bid / 100
            sale = min(max(sale, Decimal(0)), Decimal(1))
            fee_out = fee_cents(str(ticker), sale, "taker", schedule)
            if fee_in is None or fee_out is None:
                continue
            fair, mid = _dec(raw_fair), _dec(raw_mid)
            if fair is not None and mid is not None:
                gap = gap_bucket(float((fair - mid) * 100))
            else:
                tagged = sorted(t.removeprefix("gap_") for t in tags if t.startswith("gap_"))
                gap = tagged[0] if tagged and tagged[0] in GAP_BUCKETS else "unknown"
            out.append(
                {
                    "ticker": str(ticker),
                    "event": event_of(str(ticker)),
                    "side": str(side),
                    "price": price,
                    "cashout": float(clv_bid) - fee_in - fee_out,
                    "fee_in": fee_in,
                    "gap": gap,
                }
            )
    return out


def _cashout_group(rows: Sequence[dict[str, Any]], results: dict[str, str]) -> dict[str, Any]:
    entry = stats([r["cashout"] for r in rows], [r["event"] for r in rows])
    graded = [r for r in rows if r["ticker"] in results]
    holds = [
        (100.0 if results[r["ticker"]] == r["side"] else 0.0)
        - float(r["price"]) * 100
        - r["fee_in"]
        for r in graded
    ]
    events = [r["event"] for r in graded]
    entry["with_result"] = {
        "cashout": stats([r["cashout"] for r in graded], events),
        "hold": stats(holds, events),
    }
    return entry


def cashout_book(
    conn: sqlite3.Connection, schedule: _Schedule, results: dict[str, str]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, cohort in COHORTS.items():
        rows = _cohort_rows(conn, cohort, schedule)
        out[name] = {
            "label": cohort.label,
            "fee_style": cohort.fee_style,
            "all": _cashout_group(rows, results),
            "by_gap": {
                bucket: _cashout_group([r for r in rows if r["gap"] == bucket], results)
                for bucket in GAP_BUCKETS
                if any(r["gap"] == bucket for r in rows)
            },
        }
    return out


# ------------------------------------------------------------ 2/3. kickoff quotes


def kickoff_quotes(conn: sqlite3.Connection) -> dict[str, tuple[Decimal, Decimal, datetime]]:
    """ticker -> (yes_bid, yes_ask, kickoff) at T-5. A ticker scored under two kickoffs
    keeps the one matching the event's current kickoff, else the latest."""
    try:
        events = {
            str(e): _parse(k)
            for e, k in conn.execute("SELECT event_ticker,kickoff FROM event_kickoffs")
        }
    except sqlite3.OperationalError:
        events = {}
    found: dict[str, list[tuple[Decimal, Decimal, datetime]]] = {}
    for ticker, commence, raw_bid, raw_ask in conn.execute(
        "SELECT ticker,commence_time,yes_bid,yes_ask FROM closing_quotes WHERE t_minus_min=?",
        (KICKOFF_T_MINUS,),
    ):
        kick = _parse(commence)
        bid, ask = _dec(raw_bid), _dec(raw_ask)
        if kick is not None and bid is not None and ask is not None:
            found.setdefault(str(ticker), []).append((bid, ask, kick))
    out: dict[str, tuple[Decimal, Decimal, datetime]] = {}
    for ticker, options in found.items():
        current = events.get(event_of(ticker))
        matching = [o for o in options if o[2] == current]
        out[ticker] = matching[0] if matching else max(options, key=lambda o: o[2])
    return out


# clv.SHARP_CLOSE_METHODS: the stored sharp close per devig method, minus the entry price.
SHARP_COLUMNS = {
    "power": "clv_sharp_close",
    "shin": "clv_sharp_close_shin",
    "multiplicative": "clv_sharp_close_mult",
}


def sharp_closes(
    conn: sqlite3.Connection, quotes: dict[str, tuple[Decimal, Decimal, datetime]]
) -> dict[str, dict[str, Decimal]]:
    """ticker -> {method: YES-side sharp close fair}.

    Read back from the sharp close `clv.record_sharp_clv` stored on every scored row
    (fair = entry price + clv_sharp_close / 100 for the row's side), so the close is
    exactly the one clv-report uses and nothing is devigged again. Only tickers in
    `quotes` (the T-5 kickoff markets) are kept."""
    out: dict[str, dict[str, Decimal]] = {}
    for table in ("fills", "shadow_decisions", "maker_shadow"):
        present = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
        if not set(SHARP_COLUMNS.values()) <= present:
            continue
        cols = ",".join(SHARP_COLUMNS.values())
        for ticker, side, raw_price, *values in conn.execute(
            f"SELECT ticker,side,price,{cols} FROM {table} "
            "WHERE clv_sharp_close IS NOT NULL ORDER BY created_at"
        ):
            price = _dec(raw_price)
            if price is None or str(ticker) not in quotes:
                continue
            fairs = out.setdefault(str(ticker), {})
            for method, raw in zip(SHARP_COLUMNS, values, strict=True):
                clv = _dec(raw)
                if clv is None:
                    continue
                fair = price + clv / 100
                fairs[method] = fair if side == "yes" else Decimal(1) - fair
    return out


def _sides(
    quotes: dict[str, tuple[Decimal, Decimal, datetime]], results: dict[str, str]
) -> list[dict[str, Any]]:
    """Both sides of every graded market at T-5: ask, mid, whether it won."""
    sides = []
    for ticker, (bid, ask, _kick) in quotes.items():
        result = results.get(ticker)
        if result is None:
            continue
        mid = (bid + ask) / 2
        for side, side_ask, side_mid in (
            ("yes", ask, mid),
            ("no", Decimal(1) - bid, Decimal(1) - mid),
        ):
            sides.append(
                {
                    "ticker": ticker,
                    "event": event_of(ticker),
                    "side": side,
                    "ask": side_ask,
                    "mid": side_mid,
                    "won": result == side,
                }
            )
    return sides


def entry_book(
    sides: Sequence[dict[str, Any]],
    sharp: dict[str, dict[str, Decimal]],
    schedule: _Schedule,
) -> dict[str, Any]:
    rows = []
    for s in sides:
        ask = s["ask"]
        if not Decimal(0) < ask < Decimal(1):
            continue  # nothing to buy
        fee = fee_cents(s["ticker"], ask, "taker", schedule)
        if fee is None:
            continue
        gaps = {}
        for method, fair_yes in sharp.get(s["ticker"], {}).items():
            fair = fair_yes if s["side"] == "yes" else Decimal(1) - fair_yes
            gaps[method] = gap_bucket(float((fair - s["mid"]) * 100))
        rows.append(
            {
                **s,
                "value": (100.0 if s["won"] else 0.0) - float(ask) * 100 - fee,
                "band": band10(ask),
                "gaps": gaps,
            }
        )

    def group(subset: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return stats([r["value"] for r in subset], [r["event"] for r in subset])

    return {
        "all": group(rows),
        "by_band": {
            band: group([r for r in rows if r["band"] == band])
            for band in BANDS
            if any(r["band"] == band for r in rows)
        },
        "by_sharp_gap": {
            method: {
                bucket: group([r for r in rows if r["gaps"].get(method) == bucket])
                for bucket in GAP_BUCKETS
                if any(r["gaps"].get(method) == bucket for r in rows)
            }
            for method in METHODS
        },
    }


def _calibration(points: Sequence[tuple[float, bool, str]]) -> dict[str, Any]:
    """(forecast probability, won, event) -> per-band win rate against the forecast."""
    by_band: dict[str, Any] = {}
    for band in BANDS:
        subset = [p for p in points if band10(p[0]) == band]
        if not subset:
            continue
        diffs = [(100.0 if won else 0.0) - prob * 100 for prob, won, _ in subset]
        clustered = clustered_mean(diffs, [e for _, _, e in subset])
        by_band[band] = {
            "rows": len(subset),
            "games": len({e for _, _, e in subset}),
            "forecast": sum(p for p, _, _ in subset) / len(subset) * 100,
            "won": sum(1 for _, w, _ in subset if w) / len(subset) * 100,
            "diff": clustered["mean"],
            "ci95": clustered["ci95"],
        }
    return by_band


def _brier(points: Sequence[tuple[float, bool]]) -> float | None:
    if not points:
        return None
    return sum((p - (1.0 if won else 0.0)) ** 2 for p, won in points) / len(points)


def calibration(
    sides: Sequence[dict[str, Any]], sharp: dict[str, dict[str, Decimal]]
) -> dict[str, Any]:
    """Both sides by band; Brier on YES sides only (a NO side repeats its YES side)."""
    kalshi = [(float(s["mid"]), bool(s["won"]), str(s["event"])) for s in sides]
    yes = [s for s in sides if s["side"] == "yes"]
    out: dict[str, Any] = {
        "kalshi": {
            "markets": len(yes),
            "games": len({s["event"] for s in yes}),
            "brier": _brier([(float(s["mid"]), bool(s["won"])) for s in yes]),
            "by_band": _calibration(kalshi),
        },
        "sharp": {},
    }
    for method in METHODS:
        points: list[tuple[float, bool, str]] = []
        yes_sharp: list[tuple[float, bool]] = []
        yes_kalshi: list[tuple[float, bool]] = []
        for s in sides:
            fair_yes = sharp.get(s["ticker"], {}).get(method)
            if fair_yes is None:
                continue
            fair = float(fair_yes) if s["side"] == "yes" else 1.0 - float(fair_yes)
            points.append((fair, bool(s["won"]), str(s["event"])))
            if s["side"] == "yes":
                yes_sharp.append((fair, bool(s["won"])))
                yes_kalshi.append((float(s["mid"]), bool(s["won"])))
        out["sharp"][method] = {
            "markets": len(yes_sharp),
            "games": len({e for _, _, e in points}),
            "brier": _brier(yes_sharp),
            "kalshi_brier_same_markets": _brier(yes_kalshi),
            "by_band": _calibration(points),
        }
    return out


# ------------------------------------------------------------------------- report


def books_report(conn: sqlite3.Connection) -> dict[str, Any]:
    schedule = _Schedule(_fee_schedule(conn))
    results = results_map(conn)
    quotes = kickoff_quotes(conn)
    sharp = sharp_closes(conn, quotes)
    sides = _sides(quotes, results)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rule": RULE,
        "min_games": MIN_GAMES,
        "results_known": len(results),
        "kickoff_markets": len(quotes),
        "cashout": cashout_book(conn, schedule, results),
        "entry": entry_book(sides, sharp, schedule),
        "calibration": calibration(sides, sharp),
        "paths": paths_books(conn, results, quotes, schedule),
        "methods": METHODS,
    }


def _f(value: float | None, digits: int = 2) -> str:
    return "–" if value is None else f"{value:+.{digits}f}"


def _ci(ci: Sequence[float] | None) -> str:
    return "–" if ci is None else f"[{ci[0]:+.2f},{ci[1]:+.2f}]"


def _book_line(group: str, s: dict[str, Any]) -> str:
    return (
        f"    {group:<26}{s['rows']:>6}{s['games']:>6}{_f(s['mean']):>8}{_ci(s['ci95']):>18}  "
        f"{s['label']}"
    )


_BOOK_HEAD = f"    {'group':<26}{'rows':>6}{'games':>6}{'mean':>8}{'95% interval':>18}  verdict"


def format_books(report: dict[str, Any]) -> str:
    lines = [report["rule"], f"Markets with a known result: {report['results_known']}", ""]
    lines.append("== 1. Kickoff cash-out (sell at the bid 5 min before kickoff, both fees)")
    for name, cohort in report["cashout"].items():
        a = cohort["all"]
        lines.append(f"  {cohort['label']} [{name}]")
        if a["rows"] == 0:
            lines.append("    no rows with a clean close")
            continue
        lines.append(_BOOK_HEAD)
        lines.append(_book_line("sell at kickoff", a))
        for bucket, s in cohort["by_gap"].items():
            lines.append(_book_line(f"  gap {bucket}", s))
        w = a["with_result"]
        if w["hold"]["rows"]:
            lines.append(f"    rows with a known result ({w['hold']['rows']}):")
            lines.append(_book_line("  sell at kickoff", w["cashout"]))
            lines.append(_book_line("  hold to the end", w["hold"]))
    lines.append("")
    entry = report["entry"]
    lines.append("== 2. Kickoff entry (buy either side at the ask 5 min before kickoff, held)")
    lines.append(_BOOK_HEAD)
    lines.append(_book_line("all sides", entry["all"]))
    for band, s in entry["by_band"].items():
        lines.append(_book_line(f"  ask {band}", s))
    for method, by in entry["by_sharp_gap"].items():
        if by:
            lines.append(f"  by sharp close minus Kalshi mid ({report['methods'][method]}):")
            for bucket, s in by.items():
                lines.append(_book_line(f"  gap {bucket}", s))
    lines.append("")
    cal = report["calibration"]
    lines.append("== 3. Calibration (forecast vs how often the side won, both sides)")
    k = cal["kalshi"]
    lines.append(
        f"  Kalshi mid 5 min before kickoff: {k['markets']} markets, {k['games']} games, "
        f"Brier {_b(k['brier'])}"
    )
    lines.extend(_cal_lines(k["by_band"]))
    for method, c in cal["sharp"].items():
        lines.append(
            f"  Sharp close ({report['methods'][method]}): {c['markets']} markets, "
            f"{c['games']} games, Brier {_b(c['brier'])} "
            f"(Kalshi on the same markets {_b(c['kalshi_brier_same_markets'])})"
        )
        lines.extend(_cal_lines(c["by_band"]))
    lines.extend(_paths_lines(report.get("paths", {})))
    return "\n".join(lines)


def _paths_lines(paths: dict[str, Any]) -> list[str]:
    from prediction_bot.price_paths import EXIT_LABELS

    if not paths.get("stored_rows"):
        return ["", "== 4-6. Price-path books: no price paths stored yet (pbot paths-sync)"]
    lines = ["", f"== 4. In-game replay (price-path rows stored: {paths['stored_rows']})"]
    for book, label in (
        ("fills", "the bot's real fills"),
        ("kickoff_mid", "every tracked side entered at the kickoff mid"),
    ):
        data = paths["replay"][book]
        lines.append(f"  {label}:")
        lines.append(_BOOK_HEAD)
        for rule, s in data["all"].items():
            lines.append(_book_line(EXIT_LABELS[rule], s))
        for band, rules in data["by_band"].items():
            lines.append(f"    entry {band}:")
            for rule, s in rules.items():
                lines.append(_book_line(f"  {EXIT_LABELS[rule]}", s))
    cal = paths["ingame_calibration"]
    lines.append("")
    lines.append(
        f"== 5. In-game calibration: {cal['marks']} 5-minute marks, {cal['games']} games "
        "(both sides)"
    )
    lines.extend(_cal_lines(cal["by_band"]))
    lines.append("")
    lines.append("== 6. Resting exit (practice resting orders with a fill)")
    lines.append(_BOOK_HEAD + "  fill rate")
    rest = paths["resting_exit"]
    lines.append(_book_line("sell at T-5 bid", rest["kickoff_bid"]))
    for offset in (1, 2, 3):
        s = rest[f"plus{offset}"]
        rate = "–" if s["fill_rate"] is None else f"{s['fill_rate']:.0%}"
        lines.append(_book_line(f"rest at +{offset}c", s) + f"  {rate}")
    return lines


def _b(value: float | None) -> str:
    return "–" if value is None else f"{value:.4f}"


def _cal_lines(by_band: dict[str, Any]) -> list[str]:
    out = [
        f"    {'band':<10}{'rows':>6}{'games':>6}{'forecast':>10}{'won':>8}{'won-fc':>8}"
        f"{'95% interval':>18}"
    ]
    for band, b in by_band.items():
        out.append(
            f"    {band:<10}{b['rows']:>6}{b['games']:>6}{b['forecast']:>9.1f}%{b['won']:>7.1f}%"
            f"{_f(b['diff'], 1):>8}{_ci(b['ci95']):>18}"
        )
    return out


# ------------------------------------------------------------------ dashboard HTML


def _cell(value: object, num: bool = False) -> str:
    cls = ' class="num"' if num else ""
    return f"<td{cls}>{html.escape(str(value))}</td>"


def _table(head: Sequence[str], rows: Sequence[Sequence[str]], caption: str) -> str:
    th = "".join(f"<th>{html.escape(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(r) + "</tr>" for r in rows)
    return (
        f'<div class="tablewrap"><table><caption>{html.escape(caption)}</caption>'
        f"<thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _row(group: str, s: dict[str, Any]) -> list[str]:
    return [
        _cell(group),
        _cell(s["rows"], True),
        _cell(s["games"], True),
        _cell(_f(s["mean"]), True),
        _cell(_ci(s["ci95"]), True),
        _cell(s["label"]),
    ]


_HEAD = ("Group", "Rows", "Games", "Mean ¢", "95% interval ¢", "Verdict")


def books_html(report: dict[str, Any]) -> str:
    parts = [
        '<p class="hint">'
        + html.escape(
            "What other ways of trading the same data would have earned. Nothing here is "
            "traded. " + report["rule"] + " Sales hit the bid and pay the taker fee."
        )
        + "</p>"
    ]
    rows: list[list[str]] = []
    for cohort in report["cashout"].values():
        a = cohort["all"]
        if a["rows"] == 0:
            continue
        rows.append(_row(cohort["label"] + ": sell at kickoff", a))
        for bucket, s in cohort["by_gap"].items():
            rows.append(_row(f"   sharp gap {bucket}", s))
        w = a["with_result"]
        if w["hold"]["rows"]:
            rows.append(_row("   (known result) sell at kickoff", w["cashout"]))
            rows.append(_row("   (known result) hold to the end", w["hold"]))
    parts.append(
        _table(
            _HEAD,
            rows,
            "1. Kickoff cash-out: sold at the bid 5 minutes before kickoff, entry and exit "
            "fees paid. Also the round-trip book.",
        )
    )
    entry = report["entry"]
    rows = [_row("All sides", entry["all"])]
    rows += [_row(f"Ask {band}", s) for band, s in entry["by_band"].items()]
    for method, by in entry["by_sharp_gap"].items():
        rows += [
            _row(f"Sharp − mid ({report['methods'][method]}) {bucket}", s)
            for bucket, s in by.items()
        ]
    parts.append(
        _table(
            _HEAD,
            rows,
            "2. Kickoff entry: either side bought at the ask 5 minutes before kickoff, "
            "held to the result, taker fee paid.",
        )
    )
    cal = report["calibration"]
    cal_rows: list[list[str]] = []
    sources = [("Kalshi mid", cal["kalshi"])] + [
        (f"Sharp close ({report['methods'][m]})", c) for m, c in cal["sharp"].items()
    ]
    for name, c in sources:
        brier = _b(c["brier"])
        for band, b in c["by_band"].items():
            cal_rows.append(
                [
                    _cell(f"{name} (Brier {brier})"),
                    _cell(band),
                    _cell(b["rows"], True),
                    _cell(b["games"], True),
                    _cell(f"{b['forecast']:.1f}%", True),
                    _cell(f"{b['won']:.1f}%", True),
                    _cell(_ci(b["ci95"]), True),
                ]
            )
    parts.append(
        _table(
            ("Forecast", "Band", "Rows", "Games", "Forecast", "Won", "Won − forecast 95% ¢"),
            cal_rows,
            "3. Calibration: how often sides at each price won (both sides of each market).",
        )
    )
    parts.append(_paths_html(report.get("paths", {})))
    return "".join(parts)


def _paths_html(paths: dict[str, Any]) -> str:
    from prediction_bot.price_paths import EXIT_LABELS

    if not paths.get("stored_rows"):
        return '<p class="hint">Price-path books: no price paths stored yet.</p>'
    rows: list[list[str]] = []
    for book, label in (("fills", "Real fills"), ("kickoff_mid", "Tracked sides at kickoff mid")):
        data = paths["replay"][book]
        rows += [_row(f"{label}: {EXIT_LABELS[r]}", s) for r, s in data["all"].items()]
        for band, rules in data["by_band"].items():
            rows += [_row(f"   entry {band}: {EXIT_LABELS[r]}", s) for r, s in rules.items()]
    out = _table(
        _HEAD,
        rows,
        "4. In-game replay: hold vs selling at the first 5-minute mark where the bid reaches "
        "2x entry, entry +10c, entry +20c, or falls to half the entry. Sales pay the taker fee.",
    )
    cal = paths["ingame_calibration"]
    out += _table(
        ("Band", "Rows", "Games", "Forecast", "Won", "Won − forecast 95% ¢"),
        [
            [
                _cell(band),
                _cell(b["rows"], True),
                _cell(b["games"], True),
                _cell(f"{b['forecast']:.1f}%", True),
                _cell(f"{b['won']:.1f}%", True),
                _cell(_ci(b["ci95"]), True),
            ]
            for band, b in cal["by_band"].items()
        ],
        f"5. In-game calibration: 5-minute in-game mids against the result "
        f"({cal['marks']} marks, {cal['games']} games).",
    )
    rest = paths["resting_exit"]
    rows = [_row("Sell at the bid 5 min before kickoff", rest["kickoff_bid"])]
    for offset in (1, 2, 3):
        s = rest[f"plus{offset}"]
        rate = "–" if s["fill_rate"] is None else f"{s['fill_rate']:.0%}"
        rows.append(_row(f"Rest a sell at entry +{offset}c (filled {rate})", s))
    out += _table(
        _HEAD,
        rows,
        "6. Resting exit: practice resting orders with a fill, with a sell parked above the "
        "entry until the kickoff buffer (fills only on a trade through it, maker fee), "
        "otherwise sold at the kickoff bid.",
    )
    return out


def dumps(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, default=str)
