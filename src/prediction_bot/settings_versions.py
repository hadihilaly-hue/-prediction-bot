"""Settings versions: label every run and bet with the betting settings it ran under.

`betting_settings` returns, as a sorted dict, every setting that can change which bets
are picked, their price, size, timing or cash (`BETTING`). Everything else (paths, API
bases, keys, odds-pull pacing, report options) is listed in `NOT_BETTING` and left out;
a test fails if a setting is in neither list, so a new setting must be classified.
Secrets are never in the dict.

`version_id` is a short hash of that dict. `record` (called once per `pbot paper` run)
keeps one `settings_versions` row per id with first and last seen times, the dict as
JSON and a one-line diff against the previous version ("v2_min_net_edge 0.005 -> 0.003"),
and points `settings_current` at it. SQLite triggers then stamp that id on every new row
of runs, fills, paper_orders, shadow_decisions and maker_shadow (column
`settings_version`), so no betting code changes. Rows written before versions existed
stay NULL and read as "before versions".
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from prediction_bot.config import Settings

BEFORE = "before versions"
STAMPED = ("runs", "fills", "paper_orders", "shadow_decisions", "maker_shadow")

# Settings that can change which bets are picked, their price, size, timing or cash.
BETTING = frozenset(
    {
        "mode",
        "rules_version",
        "shadow_strategies",
        "v2_disabled_sports",
        "exp_line_move_points",
        "exp_road_dog_enabled",
        "exp_road_dog_mode",
        "exp_road_dog_position_bankroll_fraction",
        "exp_road_dog_high_attention_events",
        "exp_road_dog_rivalries",
        "kickoff_buffer_minutes",
        "kickoff_buffer_default_minutes",
        "max_gross_edge",
        "big_edge_whitelist",
        "in_play_consensus_high",
        "in_play_consensus_low",
        "in_play_first_consensus_min",
        "in_play_first_consensus_max",
        "in_play_kalshi_price_min",
        "in_play_kalshi_price_max",
        "in_play_consensus_jump",
        "fee_rounding",
        "v2_min_net_edge",
        "v2_longshot_price",
        "v2_longshot_min_gross",
        "v2_price_floor",
        "v2_price_ceiling",
        "v2_max_spread",
        "min_books",
        "min_books_by_sport",
        "max_book_spread",
        "longshot_haircut",
        "v3_devig_method",
        "v3_longshot_haircut",
        "v3_allow_soft_reference",
        "v3_low_price_threshold_multiplier",
        "v3_low_price_below",
        "v3_large_gap_mode",
        "v3_large_gap_max",
        "v3_min_open_interest",
        "v3_min_ask_depth",
        "v3_max_book_age_hours",
        "v3_single_sharp_cohort",
        "v3_dq_stop_fraction",
        "v3_no_reentry",
        "v3_execution",
        "v3_maker_gate_min_positions",
        "v3_maker_gate_min_scored",
        "v3_maker_gate_min_filled_clv",
        "v3_maker_gate_min_queue_fills",
        "v3_maker_cancel_move",
        "v3_maker_shadow_min_edge",
        "v3_maker_ttl_minutes",
        "v2_kelly_fraction",
        "sizing_mode",
        "injury_gate",
        "injury_gate_block_opponent",
        "v2_position_bankroll_fraction",
        "v2_event_bankroll_fraction",
        "v2_daily_bankroll_fraction",
        "v2_total_open_bankroll_fraction",
        "odds_bookmakers",
        "paper_starting_cash",
        "max_order_notional",
        "max_position_contracts",
        "min_edge",
        "kill_switch",
        "max_daily_loss",
        "entry_style",
        "min_book_depth",
        "underdog_min_price",
        "underdog_max_price",
        "underdog_lane",
        "underdog_lane_ttl_minutes",
        "underdog_lane_max_daily_loss",
        "underdog_lane_max_open_fraction",
        "underdog_lane_max_gross_edge",
        "sharp_lane",
        "sharp_lane_take_edge",
        "sharp_lane_min_edge",
        "sharp_lane_ttl_minutes",
        "sharp_lane_order_notional",
        "sharp_lane_max_open_fraction",
        "sharp_lane_max_daily_loss",
        "sharp_lane_bands",
        "min_lead_hours",
        "entry_window_min_hours",
        "entry_window_max_hours",
        "cohort_switch",
        "cohort_force_cash",
        "trader_max_daily_loss",
        "trader_max_open_fraction",
    }
)

# Settings that cannot change a bet (or are secrets): never in the dict.
NOT_BETTING = frozenset(
    {
        "kalshi_api_base",
        "kalshi_api_key_id",
        "kalshi_private_key_path",
        "kalshi_private_key_pem",
        "odds_api_key",
        "odds_api_base",
        "odds_runs_per_day",
        "odds_lookahead_hours",
        "odds_planner",
        "odds_feed_selection",
        "odds_measurement_windows",
        "odds_weekday_prior",
        "odds_trigger_daily_cap",
        "odds_trigger_min_move",
        "odds_trigger_min_gap_minutes",
        "cadence_mode",
        "cadence_calendar_path",
        "cadence_day_override",
        "paper_db_path",
        "clv_max_calls_scanner",
        "measure_feeds",
        "measure_daily_credit_cap",
        "odds_pull_plan",
        "polymarket_enabled",
        "polymarket_gamma_base",
        "polymarket_clob_base",
        "polymarket_max_requests",
        "polymarket_tags",
        "odds_entry_share",
        "odds_release_calendar",
        "release_calendar_path",
        "release_enable_feeds",
        "odds_grid",
        "odds_move_reserve",
        "plan_allowance_since",
        "results_sync_max_batches",
        "price_paths_max_calls",
        "golive_min_games",
        "golive_min_settled",
    }
)

# Never stored, whatever the lists say.
SECRETS = frozenset(
    {"kalshi_api_key_id", "kalshi_private_key_path", "kalshi_private_key_pem", "odds_api_key"}
)

# Settings that can only touch the Underdog trader: the old underdog lane's own keys (it
# only buys 10c-25c sides). Every other betting key can touch both traders, because the
# sharp lane and strict v3 can buy at any price.
UNDERDOG_ONLY_PREFIXES = ("underdog_lane", "underdog_min_price", "underdog_max_price")


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return _plain(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_plain(v) for v in value]
        return sorted(items) if isinstance(value, (set, frozenset)) else items
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def betting_settings(settings: Settings) -> dict[str, Any]:
    """Every betting setting, sorted by name, as JSON-ready values. Never a secret."""
    return {
        name: _plain(getattr(settings, name))
        for name in sorted(BETTING - SECRETS)
        if hasattr(settings, name)
    }


def version_id(values: dict[str, Any]) -> str:
    blob = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:10]


def diff_line(old: dict[str, Any] | None, new: dict[str, Any]) -> str:
    if old is None:
        return "first version"
    changes = []
    for key in sorted(set(old) | set(new)):
        if old.get(key) != new.get(key):
            changes.append(f"{key} {_show(old.get(key))} -> {_show(new.get(key))}")
    return "; ".join(changes) or "no change"


def _show(value: Any) -> str:
    if value is None:
        return "unset"
    return value if isinstance(value, str) else json.dumps(value)


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings_versions (
    id TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    diff TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings_current (
    key INTEGER PRIMARY KEY CHECK (key = 1),
    id TEXT NOT NULL
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Tables, the nullable `settings_version` columns and the stamping triggers."""
    conn.executescript(SCHEMA)
    for table in STAMPED:
        columns = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
        if not columns:
            continue
        if "settings_version" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN settings_version TEXT")
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS {table}_settings_version AFTER INSERT ON {table} "
            f"WHEN NEW.settings_version IS NULL BEGIN UPDATE {table} SET settings_version="
            "(SELECT id FROM settings_current WHERE key=1) WHERE rowid=NEW.rowid; END"
        )
    conn.commit()


def record(conn: sqlite3.Connection, settings: Settings, now: datetime | None = None) -> str:
    """Upsert this run's version, make it current, and return its id."""
    ensure_schema(conn)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    values = betting_settings(settings)
    vid = version_id(values)
    known = conn.execute("SELECT 1 FROM settings_versions WHERE id=?", (vid,)).fetchone()
    if known:
        conn.execute("UPDATE settings_versions SET last_seen=? WHERE id=?", (stamp, vid))
    else:
        prev = conn.execute(
            "SELECT settings_json FROM settings_versions ORDER BY last_seen DESC LIMIT 1"
        ).fetchone()
        conn.execute(
            "INSERT INTO settings_versions (id,first_seen,last_seen,settings_json,diff) "
            "VALUES (?,?,?,?,?)",
            (
                vid,
                stamp,
                stamp,
                json.dumps(values, sort_keys=True),
                diff_line(None if prev is None else json.loads(prev[0]), values),
            ),
        )
    conn.execute(
        "INSERT INTO settings_current (key,id) VALUES (1,?) "
        "ON CONFLICT(key) DO UPDATE SET id=excluded.id",
        (vid,),
    )
    conn.commit()
    return vid


def versions(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """id -> {first_seen, last_seen, settings, diff}; empty on a ledger without them."""
    try:
        rows = conn.execute(
            "SELECT id,first_seen,last_seen,settings_json,diff FROM settings_versions "
            "ORDER BY first_seen"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        str(i): {"first_seen": f, "last_seen": la, "settings": json.loads(s), "diff": d}
        for i, f, la, s, d in rows
    }


def resolve(conn: sqlite3.Connection, wanted: str | None, settings: Settings | None) -> str | None:
    """`all`/None -> None (no filter); `current` -> the current version (from the ledger,
    else from `settings`); anything else is an id."""
    if wanted in (None, "", "all"):
        return None
    if wanted == "current":
        try:
            row = conn.execute("SELECT id FROM settings_current WHERE key=1").fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None:
            return str(row[0])
        if settings is not None:
            return version_id(betting_settings(settings))
        return BEFORE
    return wanted


def label(version: object) -> str:
    return BEFORE if version in (None, "") else str(version)


def coverage_line(counts: dict[str, int], noun: str = "bets") -> str:
    """'Covers: before versions 121 bets; 3f2a9c1b0d 4 bets'."""
    if not counts:
        return f"Covers: no {noun}."
    parts = [f"{v} {n} {noun}" for v, n in sorted(counts.items(), key=lambda kv: kv[0] != BEFORE)]
    return "Covers: " + "; ".join(parts) + "."


def keys_touch_trader(keys: set[str], trader: str) -> bool:
    """Whether a change to `keys` can touch `trader` ('underdog' or 'edge'): lane keys of
    the old underdog lane touch only the Underdog trader; every other betting key can
    touch both (the sharp lane and strict v3 can buy at any price)."""
    for key in keys:
        underdog_only = key.startswith(UNDERDOG_ONLY_PREFIXES)
        if not underdog_only or trader == "underdog":
            return True
    return False


def changed_keys(old: dict[str, Any], new: dict[str, Any]) -> set[str]:
    return {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
