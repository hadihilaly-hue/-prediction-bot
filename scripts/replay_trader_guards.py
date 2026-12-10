"""Replay the per-trader limits over a paper ledger (cohort_switch.py, Part 2).

Every cash entry since 2026-11-11 in time order (taker fills, and cash resting orders when
placed; no-cash orders left out), classified by trader. An entry counts as blocked when
its trader's settled profit that UTC day had already reached -MAX_DAILY_LOSS at its worst
point, or when the trader's open cost (unsettled fills plus open cash orders) plus the
entry's cost would exceed OPEN_FRACTION of the bankroll (cash plus open cost from the last
`runs` row before the entry). Blocked entries are not removed from later state, so the
budget count is an upper bound.

    python scripts/replay_trader_guards.py <ledger.sqlite> [MAX_DAILY_LOSS] [OPEN_FRACTION]
"""

from __future__ import annotations

import bisect
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal as D
from typing import Any

from prediction_bot.traders import SINCE, trader_of


def utc(value: object) -> datetime:
    d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def main(path: str, max_loss: D, fraction: D) -> None:
    c = sqlite3.connect(path)
    sett = {
        t: (utc(a), r) for t, a, r in c.execute("SELECT ticker,settled_at,result FROM settlements")
    }
    runs = sorted(
        (utc(a), D(cash) + D(oc))
        for a, cash, oc in c.execute("SELECT ran_at,cash,open_cost FROM runs")
    )
    run_times = [r[0] for r in runs]
    fills = [
        {
            "id": i,
            "at": utc(at),
            "t": t,
            "side": side,
            "p": D(p),
            "n": D(n),
            "fee": D(fee),
            "tags": tags or "",
            "trader": trader_of(D(p)),
        }
        for i, at, t, side, p, n, fee, tags in c.execute(
            "SELECT id,created_at,ticker,side,price,count,fee,tags FROM fills"
        )
    ]
    fills = [f for f in fills if f["at"] >= SINCE]
    orders = [
        {
            "id": i,
            "at": utc(at),
            "end": None if status == "open" else utc(st),
            "status": status,
            "t": t,
            "cost": D(p) * D(sz) + D(fee),
            "trader": trader_of(D(p)),
        }
        for i, at, st, status, t, p, sz, fee, tags in c.execute(
            "SELECT id,created_at,status_at,status,ticker,price,size,maker_fee,tags "
            "FROM paper_orders"
        )
        if "no_cash" not in (tags or "")
    ]

    def pnl(f: dict[str, Any]) -> D:
        won = sett[f["t"]][1] == f["side"]
        return (f["n"] if won else D(0)) - f["p"] * f["n"] - f["fee"]

    entries = [
        ("fill", f["at"], f["trader"], f["p"] * f["n"] + f["fee"], f)
        for f in fills
        if "maker" not in f["tags"].split(",")
    ]
    entries += [("order", o["at"], o["trader"], o["cost"], o) for o in orders if o["at"] >= SINCE]
    entries.sort(key=lambda e: e[1])
    blocked: dict[str, list[tuple[Any, ...]]] = {"trader_daily_loss": [], "trader_budget": []}
    for kind, at, trader, cost, obj in entries:
        day = at.replace(hour=0, minute=0, second=0, microsecond=0)
        settled = sorted(
            (sett[f["t"]][0], pnl(f))
            for f in fills
            if f["trader"] == trader and f["t"] in sett and day <= sett[f["t"]][0] <= at
        )
        total = low = D(0)
        for _, value in settled:
            total += value
            low = min(low, total)
        if low <= -max_loss:
            blocked["trader_daily_loss"].append((kind, at, trader, obj))
            continue
        used = sum(
            (
                f["p"] * f["n"] + f["fee"]
                for f in fills
                if f["trader"] == trader
                and f["at"] < at
                and not (f["t"] in sett and sett[f["t"]][0] <= at)
            ),
            D(0),
        )
        used += sum(
            (
                o["cost"]
                for o in orders
                if o["trader"] == trader
                and o["at"] < at
                and (o["end"] is None or o["end"] > at)
                and o is not obj
            ),
            D(0),
        )
        i = bisect.bisect_right(run_times, at) - 1
        bankroll = runs[i][1] if i >= 0 else D(1000)
        if used + cost > bankroll * fraction:
            blocked["trader_budget"].append((kind, at, trader, obj))
    filled = {o for (o,) in c.execute("SELECT id FROM paper_orders WHERE status='filled'")}
    lost = sum(
        1
        for rows in blocked.values()
        for kind, _at, _t, obj in rows
        if kind == "fill" or obj["id"] in filled
    )
    print(
        f"entries {len(entries)}; blocked: "
        + ", ".join(f"{k} {len(v)}" for k, v in blocked.items())
    )
    for reason, rows in blocked.items():
        print(f"  {reason}: {dict(Counter((r[0], r[2]) for r in rows))}")
    print(f"real cash bets that would not have happened: {lost} of {len(fills)}")


if __name__ == "__main__":
    main(
        sys.argv[1],
        D(sys.argv[2]) if len(sys.argv) > 2 else D(50),
        D(sys.argv[3]) if len(sys.argv) > 3 else D("0.60"),
    )
