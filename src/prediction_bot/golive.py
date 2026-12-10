"""The go-live test: "Is anything ready for real money?" Display only. It never enables
anything: live trading stays off whatever this says.

One row per trader (all leagues) and per trader and league, from the trader split and
league mapping of traders.py. A row is **Ready** only when all of these hold:

1. at least `golive_min_games` (100) graded games;
2. every graded bet ran under the current settings version, or under versions whose
   changes from the current one do not touch that trader (settings_versions.py); bets
   from before versions existed fail this item, since their settings are not recorded;
3. the price move after buying, after the entry fee, has its whole game-clustered 95%
   range above zero;
4. at least `golive_min_settled` (60) settled bets, with wins not below what the entry
   prices implied;
5. its cash is not switched off (`cash_switched_off`, the cohort switch of
   cohort_switch.py; a cohort forced back on counts as on).

**Not working**: 30+ graded games (the clv-report rule) and the whole range after fees
below zero. Otherwise **Not yet**.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from prediction_bot.clv_report import MIN_GAMES, _fee_schedule, _Schedule, clustered_mean, fee_cents
from prediction_bot.settings_versions import BEFORE, changed_keys, keys_touch_trader, versions
from prediction_bot.traders import (
    LEAGUE_ORDER,
    TRADER_NAMES,
    TRADERS,
    Bet,
    league_of,
    load_bets,
)

if TYPE_CHECKING:
    from prediction_bot.config import Settings

READY, NOT_YET, NOT_WORKING = "Ready", "Not yet", "Not working"


def cash_switched_off(
    conn: sqlite3.Connection, trader: str, group: str, settings: Settings
) -> bool:
    """Whether paper cash is switched off for this trader and league group."""
    from prediction_bot.cohort_switch import cash_state

    return bool(cash_state(conn, settings, trader, group)["state"] == "off")


def _net(bet: Bet, schedule: _Schedule) -> float | None:
    if bet.clv_kalshi is None or bet.price is None:
        return None
    style = "maker" if "maker" in bet.tags else "taker"
    fee = fee_cents(bet.ticker, bet.price, style, schedule)  # type: ignore[arg-type]
    return None if fee is None else bet.clv_kalshi - fee


def evaluate(
    bets: Sequence[Bet],
    trader: str,
    *,
    current: str | None,
    known: dict[str, dict[str, Any]],
    schedule: _Schedule,
    min_games: int,
    min_settled: int,
    switched_off: bool,
) -> dict[str, Any]:
    graded = [(b, n) for b in bets if (n := _net(b, schedule)) is not None]
    games = len({b.event for b, _ in graded})
    stats = clustered_mean([n for _, n in graded], [b.event for b, _ in graded])
    ci = stats["ci95"]
    settled = [b for b in bets if b.settled]
    wins = sum(1 for b in settled if b.won)
    implied = sum(float(b.price or 0) for b in settled)

    # Item 2: settings.
    by_version: dict[str, int] = {}
    for b, _ in graded:
        by_version[b.settings_version] = by_version.get(b.settings_version, 0) + 1
    before = by_version.get(BEFORE, 0)
    others = sorted(v for v in by_version if v not in (BEFORE, current))
    current_settings = known.get(current or "", {}).get("settings")
    untouched = [
        v
        for v in others
        if current_settings is not None
        and v in known
        and not keys_touch_trader(changed_keys(known[v]["settings"], current_settings), trader)
    ]
    touched = [v for v in others if v not in untouched]
    settings_ok = bool(graded) and before == 0 and not touched
    if not graded:
        settings_text = "no graded bets yet"
    elif before:
        settings_text = f"{before} of {len(graded)} graded bets are from before versions"
    elif touched:
        settings_text = (
            f"bets under versions that changed this trader's settings: {', '.join(touched)}"
        )
    elif untouched:
        settings_text = (
            f"current version and {', '.join(untouched)} (their changes do not touch this trader)"
        )
    else:
        settings_text = "all under the current version"

    games_ok = games >= min_games
    range_ok = ci is not None and ci[0] > 0
    settled_ok = len(settled) >= min_settled and wins >= implied
    checks: dict[str, dict[str, Any]] = {
        "games": {"ok": games_ok, "text": f"{games} of {min_games} games"},
        "settings": {"ok": settings_ok, "text": settings_text},
        "range": {
            "ok": range_ok,
            "text": "no range yet"
            if ci is None
            else f"range {ci[0]:+.1f}¢ to {ci[1]:+.1f}¢ (mean {stats['mean']:+.1f}¢)",
        },
        "settled": {
            "ok": settled_ok,
            "text": f"{len(settled)} of {min_settled} settled; {wins} wins vs "
            f"{implied:.1f} implied",
        },
        "cash": {"ok": not switched_off, "text": "switched off" if switched_off else "on"},
    }
    if all(c["ok"] for c in checks.values()):
        status = READY
    elif games >= MIN_GAMES and ci is not None and ci[1] < 0:
        status = NOT_WORKING
    else:
        status = NOT_YET
    return {"status": status, "checks": checks, "graded_games": games}


def golive_table(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    from prediction_bot.settings_versions import resolve

    bets = load_bets(conn)
    current = resolve(conn, "current", settings)
    known = versions(conn)
    schedule = _Schedule(_fee_schedule(conn))
    rows = []
    for trader in TRADERS:
        mine = [b for b in bets if b.trader == trader]
        leagues = {b.league for b in mine}
        ordered = [n for n in LEAGUE_ORDER if n in leagues] + sorted(leagues - set(LEAGUE_ORDER))
        for league in (None, *ordered):
            subset = mine if league is None else [b for b in mine if b.league == league]
            group = None if league is None else league_of(subset[0].ticker)[1]
            off = group is not None and cash_switched_off(conn, trader, group, settings)
            rows.append(
                {
                    "trader": trader,
                    "name": TRADER_NAMES[trader],
                    "league": league or "All leagues",
                    **evaluate(
                        subset,
                        trader,
                        current=current,
                        known=known,
                        schedule=schedule,
                        min_games=settings.golive_min_games,
                        min_settled=settings.golive_min_settled,
                        switched_off=off,
                    ),
                }
            )
    ready = [f"{r['name']}, {r['league']}" for r in rows if r["status"] == READY]
    return {
        "current_version": current,
        "min_games": settings.golive_min_games,
        "min_settled": settings.golive_min_settled,
        "headline": "Ready: " + "; ".join(ready) if ready else "Nothing is ready yet.",
        "rows": rows,
    }


CHECK_LABELS = {
    "games": "Graded games",
    "settings": "Settings",
    "range": "Price move after fees",
    "settled": "Settled bets",
    "cash": "Cash",
}


def format_golive(table: dict[str, Any]) -> str:
    lines = [
        table["headline"],
        f"Thresholds: {table['min_games']} graded games, {table['min_settled']} settled bets. "
        f"Current settings version: {table['current_version']}. Live trading stays off.",
    ]
    for r in table["rows"]:
        lines.append(f"  {r['name']} / {r['league']}: {r['status']}")
        for key, label in CHECK_LABELS.items():
            c = r["checks"][key]
            lines.append(f"    [{'x' if c['ok'] else ' '}] {label}: {c['text']}")
    return "\n".join(lines)
