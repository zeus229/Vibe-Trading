"""Holdings of a snapshot valued wholly in one native currency, without FX.

Sources declared as native report every amount in their own currency and hold
no exchange rate. This module combines such a snapshot by instrument only after
each account passes ``native_receipt_matches``. It never converts, estimates or
fills a value: anything it cannot reconcile raises ``ValueError`` with the
reason, for the caller to show as is.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from src.portfolio.changes import native_receipt_matches
from src.portfolio.imports import aware_time


class AllocationError(ValueError):
    """An allocation that cannot be calculated or saved, with a ``code`` the page can translate."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class NativeHolding:
    """One instrument combined across the accounts that hold it."""

    canonical_id: str
    symbol: str
    name: str | None
    asset_type: str | None
    asset_class: str | None
    value: Decimal = Decimal(0)
    accounts: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class NativeBook:
    """A reconciled native snapshot: holdings, cash and accounts in ``currency``."""

    currency: str
    total: Decimal
    cash: Decimal
    holdings: list[NativeHolding]
    accounts: list[dict[str, Any]]
    cash_detail: dict[str, Decimal] | None


def _amount(value: Any, what: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        number = Decimal("NaN")
    if isinstance(value, bool) or value is None or not number.is_finite():
        raise AllocationError("snapshot", f"The snapshot has no valid {what}. Refresh the portfolio.")
    return number


def holding_id(row: dict[str, Any]) -> str:
    """Identify an instrument across sources: ISIN first, then the source's own ID.

    Args:
        row: A captured position.

    Returns:
        ``ISIN:…``, ``SOURCE:<broker>:<id>`` or an explicit ``UNRESOLVED:…`` key.
    """
    isin = str(row.get("isin") or "").strip().upper()
    if isin:
        return f"ISIN:{isin}"
    source_id = str(row.get("source_instrument_id") or "").strip()
    broker = str(row.get("broker") or "").strip().lower()
    if source_id and broker:
        return f"SOURCE:{broker}:{source_id}"
    market = str(row.get("market") or row.get("broker") or "?").strip().upper()
    return f"UNRESOLVED:{market}:{row.get('native_currency') or '?'}:{str(row.get('symbol') or '').strip().upper()}"


def native_book(snapshot: dict[str, Any]) -> NativeBook:
    """Combine a complete native snapshot by instrument after reconciling each account.

    Args:
        snapshot: A stored snapshot whose accounts all report one native currency.

    Returns:
        The reconciled holdings, cash and account totals.

    Raises:
        ValueError: The snapshot is incomplete, mixes currencies, includes an
            unpriced or short holding, or an account does not reconcile.
    """
    if snapshot.get("complete") is not True:
        raise AllocationError("snapshot", "The snapshot is incomplete. Refresh every source before analyzing it.")
    accounts = snapshot.get("accounts") or []
    currencies = {row.get("native_currency") for row in accounts}
    if not accounts or None in currencies:
        raise AllocationError("currency", "Every account must be valued in its own currency. This snapshot is converted to USD.")
    if len(currencies) != 1:
        raise AllocationError(
            "currency",
            "Accounts use different currencies (" + ", ".join(sorted(currencies)) + ") and no exchange rate "
            "was captured, so they cannot be combined."
        )
    (currency,) = currencies
    now = datetime.now(timezone.utc)
    positions = snapshot.get("positions") or []
    holdings: dict[str, NativeHolding] = {}
    rows = []
    total = cash = Decimal(0)
    cash_detail: dict[str, Decimal] | None = {}
    for account in accounts:
        source = account.get("source_id")
        metadata = account.get("import_metadata")
        if metadata and aware_time(metadata["expires_at"]) <= now:
            raise AllocationError("snapshot", "Imported evidence is stale. Import a new export before analyzing it.")
        lots = [row for row in positions if row.get("source_id") == source]
        if account.get("status") != "ok" or not native_receipt_matches(account, lots):
            raise AllocationError("reconcile", f"Account {account.get('label') or source} does not reconcile. Refresh the portfolio.")
        if _amount(account["unpriced_or_other_native"], "unpriced value") != 0 or any(not lot["priced"] for lot in lots):
            raise AllocationError("unpriced", "Every holding must be identified and priced. Some value has no price or classification.")
        account_cash = (_amount(account["cash_native"], "cash")
                        + _amount(account["unsettled_cash_native"], "unsettled cash"))
        account_total = _amount(account["total_native"], "account total")
        if account_cash < 0 or account_total <= 0:
            raise AllocationError("negative", "Account cash or net assets are negative. Check debt and pending settlements.")
        for lot in lots:
            value = _amount(lot["market_value_native"], "position value")
            if value < 0 or _amount(lot.get("quantity"), "quantity") < 0:
                raise AllocationError("negative", "Only long positions can be analyzed. Check short or negative holdings.")
            key = holding_id(lot)
            item = holdings.setdefault(key, NativeHolding(
                key, str(lot.get("symbol") or "").strip().upper(), lot.get("name"), lot.get("asset_type"),
                lot.get("source_asset_class") or lot.get("asset_type")))
            if (item.asset_type, item.asset_class) != (lot.get("asset_type"), lot.get("source_asset_class") or lot.get("asset_type")):
                raise AllocationError("classification", f"{key} is classified differently by two sources. Check its listing before analyzing it.")
            item.value += value
            item.accounts[source] = item.accounts.get(source, Decimal(0)) + value
        semantics = account.get("cash_semantics")
        if cash_detail is not None and isinstance(semantics, dict):
            for key, name in (("settled", "settled_cash"), ("pending", "unsettled_signed"), ("economic", "economic_cash")):
                raw = next((v for k, v in semantics.items() if k.startswith(name)), None)
                if raw is None:
                    cash_detail = None
                    break
                cash_detail[key] = cash_detail.get(key, Decimal(0)) + _amount(raw, "cash detail")
        else:
            cash_detail = None
        total += account_total
        cash += account_cash
        rows.append({"source_id": source, "label": account.get("label"), "total": account_total, "cash": account_cash})
    if abs(sum((item.value for item in holdings.values()), Decimal(0)) + cash - total) > Decimal("0.00001") * len(accounts):
        raise AllocationError("reconcile", "Holdings and cash do not add up to net assets. Refresh the portfolio.")
    if cash_detail is not None and abs(cash_detail["economic"] - cash) > Decimal("0.00001") * len(accounts):
        raise AllocationError("reconcile", "Reported cash does not match the source's cash detail. Refresh the portfolio.")
    ordered = sorted(holdings.values(), key=lambda item: (-item.value, item.canonical_id))
    return NativeBook(currency, total, cash, ordered, rows, cash_detail or None)
