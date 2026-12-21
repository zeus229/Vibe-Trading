"""Validate daily valuation series that a connector reads from its own records.

A connector that declares ``portfolio_history.read`` may return the account's
end-of-day values as recorded by the source. Vibe stores nothing from this
read and computes no return or exchange rate: the series is shown beside, never
merged with, Vibe's own snapshots. Anything outside the contract is rejected.
"""

from __future__ import annotations

import math
import re
from typing import Any

from src.portfolio.iso4217 import is_iso_currency

CONTRACT = "portfolio_history.v1"
CAPABILITY = "portfolio_history.read"
BASES = ("observed", "reconciled", "estimated")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TEXT = re.compile(r"[A-Za-z0-9 _.:/()+-]{1,80}")
_MAX_POINTS = 4000


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and _TEXT.fullmatch(value) else None


def checked_history(payload: Any) -> dict[str, Any]:
    """Return a ``portfolio_history.v1`` series with only the fields Vibe shows.

    Args:
        payload: Connector result.

    Returns:
        Native currency, declared currencies, ascending dated points and gaps.

    Raises:
        ValueError: The payload does not satisfy the contract.
    """
    if not isinstance(payload, dict) or payload.get("contract") != CONTRACT:
        raise ValueError("unsupported portfolio history contract")
    native = payload.get("native_currency")
    currencies = payload.get("currencies")
    if not isinstance(native, str) or not is_iso_currency(native) or not isinstance(currencies, dict):
        raise ValueError("portfolio history needs an ISO native currency")
    declared: dict[str, dict[str, str]] = {}
    for code, meta in currencies.items():
        role = meta.get("role") if isinstance(meta, dict) else None
        if not isinstance(code, str) or not is_iso_currency(code) or role not in {"native", "converted"}:
            raise ValueError("portfolio history currencies must be ISO codes with a role")
        if (role == "native") != (code == native):
            raise ValueError("exactly the native currency must have the native role")
        entry = {"role": role}
        if role == "converted":
            method = _text(meta.get("method"))
            if method is None:
                raise ValueError("a converted currency must name its conversion method")
            entry["method"] = method
        declared[code] = entry
    if native not in declared:
        raise ValueError("the native currency must be declared")
    points = payload.get("points")
    gaps = payload.get("gaps", [])
    if not isinstance(points, list) or not isinstance(gaps, list) or len(points) > _MAX_POINTS:
        raise ValueError("portfolio history points and gaps must be bounded lists")
    checked = []
    previous = ""
    for point in points:
        day = point.get("date") if isinstance(point, dict) else None
        values = point.get("values") if isinstance(point, dict) else None
        if not isinstance(day, str) or not _DATE.fullmatch(day) or day <= previous:
            raise ValueError("portfolio history dates must be unique and ascending")
        if point.get("basis") not in BASES or _text(point.get("quality")) is None:
            raise ValueError("each history point needs a recognized evidence basis")
        if not isinstance(values, dict) or native not in values or set(values) - declared.keys():
            raise ValueError("history values must include the native currency and use declared currencies")
        for value in values.values():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError("history values must be finite non-negative numbers")
        checked.append({"date": day, "values": {code: float(value) for code, value in values.items()},
                        "basis": point["basis"], "quality": point["quality"]})
        previous = day
    if any(not isinstance(day, str) or not _DATE.fullmatch(day) or not checked
           or not checked[0]["date"] < day < checked[-1]["date"] for day in gaps):
        raise ValueError("history gaps must fall between dated points")
    return {
        "contract": CONTRACT,
        "native_currency": native,
        "currencies": declared,
        "measure": _text(payload.get("measure")),
        "includes_cash": payload.get("includes_cash") is True,
        "includes_external_flows": payload.get("includes_external_flows") is True,
        "points": checked,
        "gaps": sorted(set(gaps) - {point["date"] for point in checked}),
    }
