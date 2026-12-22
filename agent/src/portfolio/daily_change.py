"""Date a source's aggregated daily change by the sessions of its positions.

A source may read prices on a holiday or before the open, and some holdings
(fund NAVs) move on another date than the rest. The aggregate then belongs to
those sessions, not to the day the snapshot was synced. This module only labels:
it never changes a percentage and knows no market calendar or currency.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any


def _day(value: Any) -> str | None:
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def _value(row: dict[str, Any]) -> float:
    for key in ("market_value_native", "market_value_usd"):
        value = row.get(key)
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return float(value)
    return 0.0


def dated_daily_change(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Return the reported change with the dates its own positions declare.

    Args:
        snapshot: Captured snapshot; it is not modified.

    Returns:
        The source's change with ``as_of`` set only when every contributing
        position moved on that date, ``as_of_dates`` with the weight of each
        date and ``undated_weight_pct``. The change is returned as reported when
        its positions declare no move, and ``None`` when there is no change.
    """
    change = snapshot.get("daily_change")
    if not isinstance(change, dict):
        return None
    source = next((row.get("source_id") for row in snapshot.get("accounts") or []
                   if row.get("status") == "ok" and isinstance(row.get("daily_change"), dict)), None)
    weights: dict[str | None, float] = {}
    for row in snapshot.get("positions") or []:
        pct = row.get("daily_change_pct")
        if (row.get("source_id") != source or row.get("daily_change_status") != "ready"
                or type(pct) not in (int, float) or not _value(row)):
            continue
        day = _day(row.get("daily_change_as_of"))
        weights[day] = weights.get(day, 0.0) + _value(row)
    if not weights:
        return dict(change)
    total = sum(weights.values())
    dates = sorted((day for day in weights if day), reverse=True)
    return {
        **change,
        "as_of": dates[0] if len(weights) == 1 and dates else None,
        "as_of_dates": [{"as_of": day, "weight_pct": round(weights[day] / total * 100, 2)} for day in dates],
        "undated_weight_pct": round(weights.get(None, 0.0) / total * 100, 2),
    }
