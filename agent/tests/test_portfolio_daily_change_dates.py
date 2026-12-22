"""The aggregated daily change is dated by its positions, for any source and currency."""

from __future__ import annotations

import copy

import pytest

from src.portfolio.daily_change import dated_daily_change
from src.tools.portfolio_tool import _build_daily_contributors


def _row(day, value=100.0, pct=1.0, status="ready", source="a", field="market_value_native"):
    return {"source_id": source, "symbol": f"S{day}", field: value, "daily_change_pct": pct, "daily_change_as_of": day,
            "daily_change_status": status}


def _snapshot(*rows, change=None):
    change = {"pct": 1.0, "as_of": "2026-12-22", "status": "ready"} if change is None else change
    return {"created_at": "2026-12-22T03:37:00+00:00", "daily_change": change, "positions": list(rows),
            "accounts": [{"source_id": "b", "status": "ok"}, {"source_id": "a", "status": "ok", "daily_change": change}]}


@pytest.mark.parametrize("field", ["market_value_native", "market_value_usd"])
def test_a_closed_market_keeps_the_session_date_and_every_reported_value(field):
    snapshot = _snapshot(_row("2026-12-18", field=field), _row("2026-12-18", pct=0.0, field=field))
    before = copy.deepcopy(snapshot)
    change = dated_daily_change(snapshot)
    assert (change["pct"], change["status"], change["as_of"]) == (1.0, "ready", "2026-12-18")
    assert change["as_of_dates"] == [{"as_of": "2026-12-18", "weight_pct": 100.0}] and change["undated_weight_pct"] == 0.0
    assert snapshot == before


def test_mixed_dates_have_no_single_day():
    change = dated_daily_change(_snapshot(_row("2026-12-21", 900.0), _row("2026-12-18", 60.0), _row(None, 40.0)))
    assert change["as_of"] is None and change["undated_weight_pct"] == 4.0
    assert change["as_of_dates"] == [{"as_of": "2026-12-21", "weight_pct": 90.0}, {"as_of": "2026-12-18", "weight_pct": 6.0}]


def test_only_moves_of_the_reporting_source_count():
    rows = [_row("2026-12-21"), _row("2026-12-17", source="b"), _row("2026-12-16", status="unavailable"),
            _row("2026-12-15", pct=None), _row("2026-12-14", value=None)]
    assert dated_daily_change(_snapshot(*rows))["as_of_dates"] == [{"as_of": "2026-12-21", "weight_pct": 100.0}]


def test_a_source_without_dated_positions_is_left_as_reported():
    assert dated_daily_change(_snapshot()) == {"pct": 1.0, "as_of": "2026-12-22", "status": "ready"}
    assert dated_daily_change({"daily_change": None}) is None and dated_daily_change({}) is None


def test_the_opening_state_reported_by_the_source_is_kept():
    change = {"pct": 0.0, "as_of": None, "status": "ready", "session_started": False}
    assert dated_daily_change(_snapshot(_row("2026-12-22", pct=0.0), change=change))["session_started"] is False


def test_contributors_carry_their_own_date():
    change = dated_daily_change(_snapshot(_row("2026-12-21", 900.0), _row("2026-12-18", 100.0, 5.0)))
    ranked = _build_daily_contributors({"daily_change": change, "holdings_native": {
        "CLP": [_row("2026-12-21", 900.0), _row("2026-12-18", 100.0, 5.0)]}})
    assert ranked["as_of"] is None
    assert {row["symbol"]: row["as_of"] for row in ranked["top_movers_up"]} == {"S2026-12-21": "2026-12-21", "S2026-12-18": "2026-12-18"}
