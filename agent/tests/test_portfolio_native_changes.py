"""Value change between two snapshots valued in one native currency, without any exchange rate."""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.portfolio.native_changes import explain_native_changes
from tests.test_portfolio_native_history import Harness


class Ledger(Harness):
    """Each source reports cash and (symbol, isin, quantity, value) lots that a test can change."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cash = {"broker-a": "600", "broker-b": "300"}
        self.lots = {
            "broker-a": [("AAA", "XX0000000001", "1", "400"), ("BND", "XX0000000002", "200", "300")],
            "broker-b": [("AAA", "XX0000000001", "2", "800")],
        }

    def _account(self, profile_id, **_):
        name = profile_id.removesuffix("-live-readonly")
        total = sum(Decimal(row[3]) for row in self.lots[name]) + Decimal(self.cash[name])
        return {"account": {"portfolio_value": str(total), "cash": self.cash[name], "currency": self.currency[name]}}

    def _positions(self, profile_id, **_):
        name = profile_id.removesuffix("-live-readonly")
        return {"positions": [{
            "symbol": symbol, "isin": isin, "asset_type": "bond" if symbol == "BND" else "stock",
            "quantity": quantity, "current_price": str(Decimal(value) / Decimal(quantity)), "market_value": value,
            "currency": self.currency[name], "name": symbol.title(),
        } for symbol, isin, quantity, value in self.lots[name]]}


def _pair(tmp_path, monkeypatch, currency):
    ledger = Ledger(tmp_path, monkeypatch, {"broker-a": currency, "broker-b": currency}, display=currency)
    before = ledger.service.refresh()
    # AAA rises from 400 to 500 per unit; broker-a buys one more with cash, broker-b sells one.
    ledger.lots["broker-a"][0] = ("AAA", "XX0000000001", "2", "1000")
    ledger.lots["broker-b"][0] = ("AAA", "XX0000000001", "1", "500")
    ledger.cash = {"broker-a": "100", "broker-b": "800"}
    after = ledger.service.refresh()
    return ledger, before, after


@pytest.mark.parametrize("currency", ["ARS", "CLP"])
def test_native_change_splits_price_size_and_cash_in_its_own_currency(tmp_path, monkeypatch, currency):
    ledger, before, after = _pair(tmp_path, monkeypatch, currency)

    report = ledger.service.changes(after["snapshot_id"], before["snapshot_id"], currency=currency)

    assert report["status"] == "ok" and report["valuation_basis"] == "native"
    assert report["reporting_currency"] == currency and "opening_rate_per_usd" not in report
    # Opening 1300 + 1100, closing 1400 + 1300. Units held at both ends gain 100 each.
    assert report["change"] == 300.0
    assert (report["price"], report["fx"], report["inventory"], report["cash"], report["residual"]) == (
        200.0, 0.0, 100.0, 0.0, 0.0)
    rows = {(row["account"], row["instrument"]): row for row in report["positions"]}
    assert rows["account_1", "AAA"]["price"] == 100.0 and rows["account_1", "AAA"]["inventory"] == 500.0
    assert rows["account_2", "AAA"]["price"] == 100.0 and rows["account_2", "AAA"]["inventory"] == -400.0
    assert rows["account_1", "AAA"]["canonical_id"] == "ISIN:XX0000000001"
    assert ("account_1", "BND") not in rows
    # Unchanged units attribute nothing to position size.
    assert explain_native_changes(before, before | {"snapshot_id": "same", "created_at": "2999-01-01T00:00:00+00:00"},
                                  currency=currency)["inventory"] == 0
    assert report["opposing_instruments"] == 1 and all(row.get("opposing_change") for row in rows.values())
    accounts = {row["account"]: row for row in report["accounts"]}
    assert accounts["account_1"]["cash"] == -500.0 and accounts["account_2"]["cash"] == 500.0
    for row in report["accounts"]:
        assert row["change"] == pytest.approx(row["price"] + row["fx"] + row["inventory"] + row["cash"] + row["residual"])


def test_native_change_is_not_converted_to_another_currency(tmp_path, monkeypatch):
    ledger, before, after = _pair(tmp_path, monkeypatch, "ARS")
    assert ledger.service.changes(after["snapshot_id"], before["snapshot_id"], currency="USD") == {
        "status": "unavailable", "reason": "missing_fx"}
    assert ledger.service.changes(after["snapshot_id"], before["snapshot_id"], currency="CLP")["reason"] == "missing_fx"


def test_native_change_requires_both_snapshots_to_reconcile(tmp_path, monkeypatch):
    _, before, after = _pair(tmp_path, monkeypatch, "ARS")
    next(row for row in before["positions"] if row["symbol"] == "BND")["market_value_native"] = 301.0
    assert explain_native_changes(before, after, currency="ARS") == {
        "status": "unavailable", "reason": "insufficient_evidence"}


def test_native_change_rejects_a_different_scope_or_order(tmp_path, monkeypatch):
    _, before, after = _pair(tmp_path, monkeypatch, "ARS")
    assert explain_native_changes(after, before, currency="ARS")["reason"] == "incompatible_snapshots"
    after["accounts"][1]["binding_key"] = "other"
    assert explain_native_changes(before, after, currency="ARS")["reason"] == "incompatible_snapshots"


@pytest.mark.parametrize("currency", ["ARS", "CLP"])
def test_account_comparison_shows_native_accounts_and_their_history_in_their_currency(tmp_path, monkeypatch, currency):
    ledger, before, after = _pair(tmp_path, monkeypatch, currency)

    overview = ledger.service.accounts(after["snapshot_id"])

    rows = {row["label"]: row for row in overview["accounts"] if row["environment"] == "live"}
    first = rows["broker-a"]
    assert (first["status"], first["currency"], first["nav"], first["cash"], first["invested"]) == (
        "ok", currency, 1400.0, 100.0, 1300.0)
    assert first["exposure"] == pytest.approx(1300 / 1400)
    assert first["risk"] is None and first["cash_breakdown"] is None and "valuation_basis" not in first
    assert [point["nav"] for point in first["history"]] == [1300.0, 1400.0]
    assert [point["nav"] for point in rows["broker-b"]["history"]] == [1100.0, 1300.0]
    assert "broker_risk" not in overview or overview["broker_risk"] == {"status": "unavailable"}


def test_account_comparison_shows_an_unreconciled_native_account_as_an_error(tmp_path, monkeypatch):
    ledger, _, after = _pair(tmp_path, monkeypatch, "ARS")
    snapshot = ledger.service.snapshot_by_id(after["snapshot_id"])
    from src.portfolio.accounts import account_overview

    snapshot["accounts"][0]["total_native"] = 1401.0
    row = account_overview(snapshot)["accounts"][0]
    assert (row["status"], row["currency"], row["nav"], row["invested"]) == ("error", "ARS", None, None)


def test_every_entry_point_accepts_the_native_currency_and_still_refuses_others(tmp_path, monkeypatch, capsys):
    import argparse
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from cli.commands import portfolio_parser
    from src.api import portfolio_routes
    from src.portfolio.native_changes import is_change_currency

    ledger, before, after = _pair(tmp_path, monkeypatch, "CLP")
    assert is_change_currency("CLP") and is_change_currency("USD")
    assert not any(map(is_change_currency, ("clp", "XYZ", "", None, 1)))

    monkeypatch.setattr(portfolio_routes, "PortfolioService", lambda **kwargs: ledger.service)
    app = FastAPI()
    app.dependency_overrides[portfolio_routes.require_auth] = lambda: None
    portfolio_routes.register_portfolio_routes(app)
    client = TestClient(app)
    params = {"snapshot_id": after["snapshot_id"], "baseline_id": before["snapshot_id"]}
    assert client.get("/api/portfolio/changes", params={**params, "currency": "CLP"}).json()["valuation_basis"] == "native"
    assert client.get("/api/portfolio/changes", params={**params, "currency": "XYZ"}).status_code == 422

    parser = argparse.ArgumentParser()
    portfolio_parser.register(parser.add_subparsers(dest="command"))
    assert parser.parse_args(["portfolio", "changes", "--currency", "clp"]).currency == "CLP"
    with pytest.raises(SystemExit):
        parser.parse_args(["portfolio", "changes", "--currency", "XYZ"])
    capsys.readouterr()
