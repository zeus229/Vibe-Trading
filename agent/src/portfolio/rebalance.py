"""Deterministic allocation proposals; this module has no execution transport."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from src.portfolio.changes import checked_display_rate, checked_lot
from src.portfolio.imports import aware_time
from src.portfolio.native_book import AllocationError


def _amount(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
        if number.is_finite():
            return number
    except InvalidOperation:
        pass
    raise ValueError("Missing or invalid portfolio amount. Refresh before calculating an allocation.")


def _check_accounts(snapshot):
    """Reconcile the unnetted book before combining holdings across accounts."""
    holdings = {}
    for row in snapshot["positions"]:
        value = _amount(row["market_value_usd"])
        if value < 0 or _amount(row["quantity"]) < 0:
            raise ValueError("Allocation proposals require long-only positions in each account.")
        checked_lot(row, snapshot["fx"].get("rates"))
        source = row["source_id"]
        holdings[source] = holdings.get(source, Decimal(0)) + value

    # Snapshot amounts are stored to eight decimal places. Independent rounding
    # of the cash and equity legs can differ by one unit at that precision.
    precision = Decimal("0.00000001")
    total = Decimal(0)
    for account in snapshot["accounts"]:
        amount = _amount(account["total_usd"])
        cash = _amount(account["cash_usd"])
        invested = holdings.pop(account["source_id"], Decimal(0))
        if amount < 0 or cash < 0 or abs(amount - invested - cash) > precision:
            raise ValueError("Holdings and cash must reconcile to each account's net assets. Check debt and valuations.")
        total += amount
    if holdings or abs(total - _amount(snapshot["totals"]["usd"])) > precision:
        raise ValueError("Account totals do not reconcile. Refresh the portfolio.")
    return total


def _targets(target_weights: Any, current: dict[str, Decimal]) -> dict[str, Decimal]:
    """Check user fractions against the held identities plus CASH."""
    if not isinstance(target_weights, dict) or not target_weights or set(target_weights) - current.keys():
        raise ValueError("targets must name held canonical_id values or CASH")
    target: dict[str, Decimal] = {}
    for key, raw in target_weights.items():
        try:
            if isinstance(raw, bool):
                raise ValueError("boolean allocation")
            weight = Decimal(str(raw))
            if not weight.is_finite() or not 0 <= weight <= 1:
                raise ValueError("invalid weight")
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("target weights must be finite fractions between 0 and 1") from exc
        target[key] = weight
    if abs(sum(target.values()) - Decimal(1)) > Decimal("0.00000001"):
        raise AllocationError("sum", "target weights must sum to 1")
    return target


def _rows(current: dict[str, Decimal], target: dict[str, Decimal], rate: Decimal = Decimal(1)) -> list[dict[str, Any]]:
    total = sum(current.values())
    rows = []
    for key in sorted(current):
        weight = target.get(key, Decimal(0))
        desired = total * weight
        rows.append({
            "canonical_id": key, "current_weight": float(current[key] / total),
            "target_weight": float(weight), "drift": float(weight - current[key] / total),
            "current_value": float(current[key] * rate),
            "target_value": float(desired * rate),
            "change_value": float((desired - current[key]) * rate),
        })
    return rows


def propose_native_rebalance(snapshot: dict[str, Any], target_weights: dict[str, Any]) -> dict[str, Any]:
    """Compare a snapshot valued in one native currency with user fractions, without FX.

    Args:
        snapshot: Immutable snapshot whose accounts all report the same native currency.
        target_weights: Holding IDs from ``native_book`` (or CASH) to fractions summing to one.

    Returns:
        Value-only proposals in that currency, never orders.

    Raises:
        ValueError: The snapshot does not reconcile or the target is malformed.
    """
    from src.portfolio.native_book import native_book

    book = native_book(snapshot)
    current = {item.canonical_id: item.value for item in book.holdings}
    current["CASH"] = book.cash
    target = _targets(target_weights, current)
    if book.total <= 0:
        raise ValueError("portfolio value must be positive")
    details = {item.canonical_id: item for item in book.holdings}
    rows = _rows(current, target)
    for row in rows:
        item = details.get(row["canonical_id"])
        row.update(symbol=item.symbol if item else "CASH", name=item.name if item else None,
                   asset_type=item.asset_type if item else "cash", asset_class=item.asset_class if item else "cash")
    codes = ["no_orders", "native_units"]
    limitations = ["No orders, quantities, taxes, fees or execution prices are generated.",
                   f"Values are in {book.currency} as reported by each source; no exchange rate is applied."]
    if book.cash_detail is not None and book.cash_detail["pending"] != 0:
        codes.append("pending_cash")
        limitations.append("Cash includes pending settlements as reported by the source (settled plus signed pending).")
    return {
        "mode": "proposal_only", "valuation_basis": "native", "snapshot_id": snapshot["snapshot_id"],
        "created_at": snapshot["created_at"], "currency": book.currency, "fx_as_of": None, "rows": rows,
        "cash_detail": {key: float(value) for key, value in book.cash_detail.items()} if book.cash_detail else None,
        # Codes name the first limitations, in order, so the page can translate them.
        "limitation_codes": codes,
        "limitations": limitations + snapshot.get("warnings", []),
    }


def propose_rebalance(snapshot: dict[str, Any], target_weights: dict[str, Any]) -> dict[str, Any]:
    """Compare a complete, dated snapshot with user-supplied allocation fractions.

    Args:
        snapshot: Immutable portfolio snapshot including FX and source metadata.
        target_weights: Canonical holding IDs (or CASH) to fractions summing to one.

    Returns:
        Value-only proposals in the snapshot's display currency, never orders.

    Raises:
        ValueError: If evidence is incomplete/stale or the target is malformed.
    """
    if snapshot.get("complete") is not True or (snapshot.get("fx") or {}).get("stale") is not False:
        raise ValueError("rebalancing requires a complete snapshot and a successful FX refresh")
    for account in snapshot["accounts"]:
        metadata = account.get("import_metadata")
        if metadata and aware_time(metadata["expires_at"]) <= datetime.now(timezone.utc):
            raise ValueError("imported evidence is stale; import a new export before rebalancing")
    valuation = snapshot["valuation"]
    if Decimal(str(valuation.get("unpriced_or_other_usd", 0))) != 0 or any(
        row.get("priced") is not True for row in snapshot["positions"]
    ):
        raise ValueError("rebalancing requires every included asset to be identified and priced")
    equity = _check_accounts(snapshot)
    current = {row["canonical_id"]: _amount(row["market_value_usd"]) for row in snapshot["combined_holdings"]}
    current["CASH"] = _amount(valuation["cash_usd"])
    if any(value < 0 for value in current.values()):
        raise ValueError("allocation proposals currently support long-only holdings")
    target = _targets(target_weights, current)
    total = sum(current.values())
    if abs(total - equity) > Decimal("0.00000001") * len(snapshot["accounts"]):
        raise ValueError("Combined holdings and cash do not reconcile to net assets. Check the snapshot.")
    if total <= 0 or equity <= 0:
        raise ValueError("portfolio value must be positive")
    currency = snapshot["display_currency"]
    rate = checked_display_rate(snapshot)
    rows = _rows(current, target, rate)
    return {
        "mode": "proposal_only", "snapshot_id": snapshot["snapshot_id"],
        "created_at": snapshot["created_at"], "currency": currency,
        "fx_as_of": snapshot["fx"].get("as_of"), "rows": rows,
        "limitations": ["No orders, quantities, taxes, fees or execution prices are generated.",
                        "Cash and assets absent from an imported export are outside this allocation."]
                        + snapshot.get("warnings", []),
    }
