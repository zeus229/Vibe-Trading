"""Explain the value change between two snapshots valued in one native currency.

``explain_changes`` translates every observation through USD rates. Sources that
report natively hold no rate, so that bridge is unavailable for them. This
module produces the same report shape without any conversion: price effect on
units held at both observations, position size changes at their observed
marks, cash (settled plus pending) and the unexplained remainder. It accepts a
pair only when both reconcile with ``native_receipt_matches`` and pass the same
compatibility checks as ``explain_changes``.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from src.portfolio.changes import _scope, _side, native_receipt_matches
from src.portfolio.fx import DISPLAY_RATE_CURRENCIES
from src.portfolio.imports import aware_time
from src.portfolio.iso4217 import is_iso_currency
from src.portfolio.native_book import holding_id

_ZERO = Decimal(0)


def is_change_currency(code: object) -> bool:
    """Accept a rate-backed reporting currency or any current ISO code for a native portfolio.

    Native snapshots compare only in their own currency; ``explain_native_changes``
    and ``explain_changes`` return ``missing_fx`` for anything they cannot reproduce.
    """
    return isinstance(code, str) and (code in DISPLAY_RATE_CURRENCIES or (code.isupper() and is_iso_currency(code)))
_DRIVERS = ("price", "fx", "inventory")


def native_currency(snapshot: dict[str, Any]) -> str | None:
    """Return the single native currency of a snapshot, or ``None`` if it has another basis."""
    currencies = {account.get("native_currency") for account in snapshot.get("accounts") or []}
    return next(iter(currencies)) if len(currencies) == 1 and None not in currencies else None


def native_account_balance(snapshot: dict[str, Any], account: dict[str, Any]) -> float | None:
    """Return a native account's net assets in its own currency once its receipt reconciles.

    Args:
        snapshot: Observation that holds the account's positions.
        account: Account row that reports ``native_currency``.

    Returns:
        Finite ``total_native``, or ``None`` when the account cannot be valued.
    """
    try:
        rows = [row for row in snapshot.get("positions") or [] if row.get("source_id") == account["source_id"]]
        if account["status"] != "ok" or not native_receipt_matches(account, rows):
            return None
        return float(_number(account["total_native"]))
    except (KeyError, TypeError, ValueError, ArithmeticError, InvalidOperation):
        return None


def _number(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError
    return number


def _book(snapshot: dict[str, Any], aliases: dict[str, str]):
    """Units, value and cash per account after the native receipt reconciles."""
    positions = snapshot["positions"]
    lots: dict[tuple[str, str], tuple[Decimal, Decimal, str]] = {}
    balances = {}
    for account in snapshot["accounts"]:
        source = account["source_id"]
        rows = [row for row in positions if row.get("source_id") == source]
        if account["status"] != "ok" or not native_receipt_matches(account, rows):
            raise ValueError("unreconciled")
        if any(row["priced"] is not True for row in rows):
            raise ValueError("unpriced")
        for row in rows:
            key = (aliases[source], holding_id(row))
            units, value, symbol = lots.get(key, (_ZERO, _ZERO, str(row.get("symbol") or "")))
            lots[key] = units + _number(row["quantity"]), value + _number(row["market_value_native"]), symbol
        balances[source] = (
            _number(account["total_native"]),
            _number(account["cash_native"]) + _number(account["unsettled_cash_native"]),
        )
    return lots, balances


def _mark(units: Decimal, value: Decimal) -> Decimal:
    # Value per unit keeps each source's quote convention, e.g. bonds per 100.
    return value / units if units else _ZERO


def explain_native_changes(before: dict[str, Any], after: dict[str, Any], *, currency: str) -> dict[str, Any]:
    """Reconcile the change between two native snapshots in their own currency.

    Args:
        before: Earlier stored snapshot.
        after: Later snapshot with the same sources and valuation contract.
        currency: Requested reporting currency; it must be the native one.

    Returns:
        The ``explain_changes`` report shape with ``valuation_basis`` ``native``
        and no FX effect, or an explicit unavailable reason.
    """
    try:
        if (
            before["complete"] is not True
            or after["complete"] is not True
            or before["valuation_version"] != after["valuation_version"]
            or aware_time(before["created_at"]) >= aware_time(after["created_at"])
            or _scope(before) != _scope(after)
        ):
            return {"status": "unavailable", "reason": "incompatible_snapshots"}
        if native_currency(before) != currency or native_currency(after) != currency:
            return {"status": "unavailable", "reason": "missing_fx"}
        aliases = {a["source_id"]: f"account_{i}" for i, a in enumerate(after["accounts"], 1)}
        (start, opening), (end, closing) = (_book(s, aliases) for s in (before, after))
    except (KeyError, TypeError, ValueError, ArithmeticError, InvalidOperation):
        return {"status": "unavailable", "reason": "insufficient_evidence"}

    by_account = {alias: dict.fromkeys(_DRIVERS, _ZERO) for alias in aliases.values()}
    rows = []
    movements: dict[str, list[dict[str, Any]]] = {}
    for key in sorted(start.keys() | end.keys()):
        alias, instrument = key
        q0, v0, symbol0 = start.get(key, (_ZERO, _ZERO, ""))
        q1, v1, symbol1 = end.get(key, (_ZERO, _ZERO, ""))
        common = min(abs(q0), abs(q1)).copy_sign(q0) if q0 * q1 > 0 else _ZERO
        # Unchanged units are all price; avoid division remainders in that case.
        price = v1 - v0 if q0 == q1 else common * (_mark(q1, v1) - _mark(q0, v0))
        effects = {"price": price, "fx": _ZERO, "inventory": v1 - v0 - price}
        if v0 == v1 and q0 == q1:
            continue
        for name, amount in effects.items():
            by_account[alias][name] += amount
        rows.append({
            "account": alias, "instrument": symbol1 or symbol0 or instrument, "canonical_id": instrument,
            "market": None, "asset_type": None, "currency": currency,
            "opening_quantity": float(q0), "closing_quantity": float(q1),
            "opening_side": _side(q0), "closing_side": _side(q1),
            "quantity_change": float(q1 - q0), "change": float(v1 - v0),
            **{name: float(amount) for name, amount in effects.items()},
        })
        if q0 != q1 and not instrument.startswith("UNRESOLVED:"):
            movements.setdefault(instrument, []).append(rows[-1])
    opposing = 0
    for group in movements.values():
        if len({row["quantity_change"] > 0 for row in group}) == 2:
            opposing += 1
            for row in group:
                row["opposing_change"] = True

    accounts = []
    for current in after["accounts"]:
        source = current["source_id"]
        alias = aliases[source]
        (initial, cash_start), (final, cash_end) = opening[source], closing[source]
        components = by_account[alias]
        components["cash"] = cash_end - cash_start
        components["residual"] = final - initial - sum(components.values())
        accounts.append({
            "account": alias, "opening": float(initial), "closing": float(final), "change": float(final - initial),
            "cash_effects": None, **{name: float(amount) for name, amount in components.items()},
        })
    sums = {key: sum((row[key] for row in by_account.values()), _ZERO) for key in (*_DRIVERS, "cash", "residual")}
    total = sum((closing[s][0] for s in closing), _ZERO) - sum((opening[s][0] for s in opening), _ZERO)
    return {
        "status": "ok",
        "basis": "snapshot_value_change_not_return",
        "valuation_basis": "native",
        "reporting_currency": currency,
        "from_id": before["snapshot_id"],
        "to_id": after["snapshot_id"],
        "from_at": before["created_at"],
        "to_at": after["created_at"],
        "change": float(total),
        **{name: float(amount) for name, amount in sums.items()},
        "opposing_instruments": opposing,
        "accounts": accounts,
        "positions": sorted(rows, key=lambda row: -abs(row["change"])),
    }
