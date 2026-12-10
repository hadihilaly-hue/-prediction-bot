"""Phases 1-3 must not change betting: the fixed betting inputs of tests/betting_proof.py
produce byte-identical paper orders, fills and cash to the golden file, which was made
by running the same harness with main's code (before these phases)."""

from __future__ import annotations

from pathlib import Path

from tests.betting_proof import dumps, run_scenario

GOLDEN = Path(__file__).parent / "fixtures" / "betting_proof_golden.json"


def test_orders_fills_and_cash_are_byte_identical_to_main(tmp_path: Path) -> None:
    result = dumps(run_scenario(tmp_path / "paper.sqlite"))
    assert result == GOLDEN.read_text()


def test_the_proof_covers_every_entry_path(tmp_path: Path) -> None:
    result = run_scenario(tmp_path / "paper.sqlite")
    fills = {(r["strategy"], r["price"]) for r in result["fills"]}
    orders = {(r["strategy"], r["price"]) for r in result["paper_orders"]}
    assert fills == {("sportsbook_v3", "0.56"), ("sharp_lane", "0.52")}
    assert orders == {("sharp_lane", "0.49"), ("underdog_value", "0.17")}
