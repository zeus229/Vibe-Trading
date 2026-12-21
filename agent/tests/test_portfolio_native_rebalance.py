"""Allocation of portfolios valued in one native currency, without any exchange rate."""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.portfolio.native_book import holding_id, native_book
from src.portfolio.rebalance import propose_native_rebalance
from tests.test_portfolio_native_history import Harness

BOOKS = {
    # Two accounts hold the same ISIN; one fund is known only by the source's own ID.
    "broker-a": [("AAA", "XX0000000001", None, "stock", "EQUITY", "400"), ("FND", None, "fund:FND", "fund", "FUND", "200")],
    "broker-b": [("AAA", "XX0000000001", None, "stock", "EQUITY", "100"), ("BND", "XX0000000002", None, "bond", "BOND", "300")],
}


class Book(Harness):
    def _positions(self, profile_id, **_):
        name = profile_id.removesuffix("-live-readonly")
        return {"positions": [{
            "symbol": symbol, "isin": isin, "source_instrument_id": source_id, "asset_type": kind,
            "source_asset_class": asset_class, "quantity": "1", "current_price": value, "market_value": value,
            "currency": self.currency[name], "name": symbol.title(),
        } for symbol, isin, source_id, kind, asset_class, value in BOOKS[name]]}


def _book(tmp_path, monkeypatch, currency, cash="300"):
    harness = Book(tmp_path, monkeypatch, {name: currency for name in BOOKS}, display=currency)
    harness.total = {name: str(sum(Decimal(row[-1]) for row in BOOKS[name]) + Decimal(cash)) for name in BOOKS}
    return harness, harness.service.refresh()


@pytest.mark.parametrize("currency", ["ARS", "CLP"])
def test_native_rebalance_combines_by_identity_and_returns_weights_and_amounts(tmp_path, monkeypatch, currency):
    harness, snapshot = _book(tmp_path, monkeypatch, currency)
    assert snapshot["complete"] is True and snapshot["combined_holdings"] == []

    book = native_book(snapshot)
    assert (book.currency, book.total, book.cash) == (currency, Decimal(1600), Decimal(600))
    assert [(item.canonical_id, item.value, item.asset_class) for item in book.holdings] == [
        ("ISIN:XX0000000001", Decimal(500), "EQUITY"), ("ISIN:XX0000000002", Decimal(300), "BOND"),
        ("SOURCE:broker-a:fund:FND", Decimal(200), "FUND")]
    assert book.holdings[0].accounts == {"broker-a": Decimal(400), "broker-b": Decimal(100)}

    proposal = harness.service.rebalance(snapshot["snapshot_id"], {"ISIN:XX0000000001": 0.5, "CASH": 0.5})
    rows = {row["canonical_id"]: row for row in proposal["rows"]}
    assert proposal["currency"] == currency and proposal["valuation_basis"] == "native" and proposal["fx_as_of"] is None
    assert rows["ISIN:XX0000000001"] == {
        "canonical_id": "ISIN:XX0000000001", "current_weight": 0.3125, "target_weight": 0.5, "drift": 0.1875,
        "current_value": 500.0, "target_value": 800.0, "change_value": 300.0,
        "symbol": "AAA", "name": "Aaa", "asset_type": "stock", "asset_class": "EQUITY"}
    assert rows["ISIN:XX0000000002"]["change_value"] == -300.0 and rows["CASH"]["asset_type"] == "cash"
    assert sum(row["change_value"] for row in proposal["rows"]) == 0
    assert all("order" not in key for row in proposal["rows"] for key in row)

    allocation = harness.service.native_allocation(snapshot["snapshot_id"])
    assert allocation["status"] == "ok" and allocation["cash_weight"] == 0.375
    assert [row["asset_class"] for row in allocation["asset_classes"]] == ["cash", "EQUITY", "BOND", "FUND"]
    assert [row["weight"] for row in allocation["accounts"]] == [0.5625, 0.4375]


def test_mixed_native_currencies_are_explained_not_converted(tmp_path, monkeypatch):
    harness = Book(tmp_path, monkeypatch, {"broker-a": "ARS", "broker-b": "CLP"}, display="ARS")
    harness.total = {"broker-a": "900", "broker-b": "700"}
    snapshot = harness.service.refresh()
    with pytest.raises(ValueError, match=r"different currencies \(ARS, CLP\)"):
        harness.service.rebalance(snapshot["snapshot_id"], {"CASH": 1})
    assert "ARS, CLP" in harness.service.native_allocation(snapshot["snapshot_id"])["reason"]


def _row(snapshot, source, symbol):
    return next(row for row in snapshot["positions"] if row["source_id"] == source and row["symbol"] == symbol)


@pytest.mark.parametrize("edit, reason", [
    (lambda s: _row(s, "broker-a", "AAA").update(market_value_native=401.0), "does not reconcile"),
    (lambda s: _row(s, "broker-a", "AAA").update(priced=False, market_value_native=0.0), "does not reconcile"),
    (lambda s: _row(s, "broker-a", "FND").update(source_asset_class="EQUITY"), None),
    (lambda s: s.update(complete=False), "incomplete"),
    (lambda s: s["accounts"][0].update(native_currency=None), "converted to USD"),
])
def test_snapshots_that_do_not_reconcile_are_refused(tmp_path, monkeypatch, edit, reason):
    _, snapshot = _book(tmp_path, monkeypatch, "ARS")
    edit(snapshot)
    if reason is None:  # A changed class on its own is fine: only conflicting labels for one ID are refused.
        native_book(snapshot)
        _row(snapshot, "broker-b", "AAA").update(source_asset_class="OTHER")
        reason = "classified differently"
    with pytest.raises(ValueError, match=reason):
        native_book(snapshot)


def test_unpriced_value_is_refused_even_when_it_reconciles(tmp_path, monkeypatch):
    _, snapshot = _book(tmp_path, monkeypatch, "ARS")
    account = snapshot["accounts"][0]
    account.update(unpriced_or_other_native=50.0, cash_native=account["cash_native"] - 50.0)
    with pytest.raises(ValueError, match="identified and priced"):
        native_book(snapshot)


def test_targets_must_name_held_identities_and_sum_to_one(tmp_path, monkeypatch):
    _, snapshot = _book(tmp_path, monkeypatch, "ARS")
    for targets in ({"ISIN:XX9999999999": 1}, {"CASH": 0.5}, {"CASH": True}, {"CASH": 1.5}):
        with pytest.raises(ValueError):
            propose_native_rebalance(snapshot, targets)


def test_signed_pending_cash_is_reported_with_the_proposal(tmp_path, monkeypatch):
    _, snapshot = _book(tmp_path, monkeypatch, "ARS")
    for account in snapshot["accounts"]:
        account["cash_semantics"] = {"settled_cash_ars": 500.0, "unsettled_signed_ars": -200.0,
                                     "economic_cash_ars": 300.0, "projection": "economic", "cash_field_meaning": "economic"}
    proposal = propose_native_rebalance(snapshot, {"CASH": 1})
    assert proposal["cash_detail"] == {"settled": 1000.0, "pending": -400.0, "economic": 600.0}
    assert any("pending settlements" in text for text in proposal["limitations"])
    snapshot["accounts"][0]["cash_semantics"]["economic_cash_ars"] = 250.0
    with pytest.raises(ValueError, match="cash detail"):
        native_book(snapshot)


def test_holding_identity_prefers_isin_then_the_source_id():
    assert holding_id({"isin": "xx1", "source_instrument_id": "a", "broker": "b"}) == "ISIN:XX1"
    assert holding_id({"source_instrument_id": "fund:X", "broker": "B"}) == "SOURCE:b:fund:X"
    assert holding_id({"symbol": "abc", "market": "m", "native_currency": "CLP"}) == "UNRESOLVED:M:CLP:ABC"


def test_converted_portfolios_keep_the_usd_rebalance(tmp_path, monkeypatch):
    from tests.test_portfolio_native_history import RATES

    harness = Harness(tmp_path, monkeypatch, {"usd-demo": "USD"}, display="USD", fx=lambda: RATES)
    snapshot = harness.service.refresh()
    [holding] = snapshot["combined_holdings"]
    proposal = harness.service.rebalance(snapshot["snapshot_id"], {holding["canonical_id"]: 0.5, "CASH": 0.5})
    assert "valuation_basis" not in proposal and proposal["currency"] == "USD"
    assert harness.service.native_allocation(snapshot["snapshot_id"])["status"] == "unavailable"
