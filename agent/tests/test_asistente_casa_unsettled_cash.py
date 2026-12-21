from __future__ import annotations

import pytest

from src.portfolio.config import PortfolioSettingsStore
from src.portfolio import config as portfolio_config
from src.portfolio import service as portfolio_service
from src.portfolio.service import PortfolioService
from src.portfolio.store import PortfolioStore
from src.trading import connections as trading_connections
from src.trading import verification as trading_verification
from src.trading.types import TradingProfile


def test_native_account_separates_unsettled_cash(tmp_path, monkeypatch):
    profile = TradingProfile(
        id="asistente-casa-live-readonly",
        connector="asistente-casa",
        label="Asistente Casa",
        environment="live",
        transport="local_plugin",
        capabilities=("account.read", "positions.read"),
        readonly=True,
    )
    def _profile_by_id(profile_id):
        if profile_id == profile.id:
            return profile
        raise ValueError(profile_id)

    # PortfolioService and ConnectionStore import the resolver into their own
    # modules, so patch both call sites used by this isolated local-plugin fixture.
    monkeypatch.setattr(portfolio_service, "profile_by_id", _profile_by_id)
    monkeypatch.setattr(trading_connections, "profile_by_id", _profile_by_id)
    monkeypatch.setattr(trading_verification, "profile_by_id", _profile_by_id)
    monkeypatch.setattr(portfolio_config, "profile_by_id", _profile_by_id)
    monkeypatch.setattr(portfolio_config, "list_profiles", lambda: [profile])

    settings = PortfolioSettingsStore(tmp_path / "portfolio.json")
    settings.connection_store.ensure("ars", profile.id, "ARS")
    settings.save({
        "display_currency": "ARS",
        "sources": [{
            "connection_id": "ars",
            "label": "ARS",
            "enabled": True,
            "order": 0,
            "include_cash": True,
        }],
    })
    def _get_account(profile_id, *, connection_id=None):
        assert profile_id == profile.id
        assert connection_id == "ars"
        return {"account": {
            "portfolio_value": "1000",
            "cash": "100",
            "unsettled_cash": "200",
            "currency": "ARS",
        }}

    def _get_positions(profile_id, *, connection_id=None):
        assert profile_id == profile.id
        assert connection_id == "ars"
        return {"positions": [{
            "symbol": "GGAL",
            "quantity": "1",
            "average_cost": "600",
            "current_price": "700",
            "market_value": "700",
            "currency": "ARS",
        }]}

    def _unexpected_fx():
        raise AssertionError("native ARS portfolio must not request FX")

    service = PortfolioService(
        PortfolioStore(tmp_path / "portfolio.sqlite3"),
        settings_store=settings,
        get_account=_get_account,
        get_positions=_get_positions,
        get_portfolio_snapshot=lambda profile_id, **opts: {
            "account": _get_account(profile_id, **opts),
            "positions": _get_positions(profile_id, **opts),
        },
        get_quote=lambda *args, **kwargs: {},
        fx_fetcher=_unexpected_fx,
    )

    snapshot = service.refresh()
    account = snapshot["accounts"][0]
    native = snapshot["valuation"]["native_by_currency"]["ARS"]
    allocation = service.analysis_context()["account_allocation"][0]

    assert snapshot["display_currency"] == "ARS"
    assert snapshot["totals"]["native_by_currency"]["ARS"] == 1000.0
    assert account["status"] == "ok"
    assert account["broker"] == "asistente-casa"
    assert account["native_currency"] == "ARS"
    assert account["total_native"] == 1000.0
    assert account["priced_value_native"] == 700.0
    assert account["cash_native"] == 100.0
    assert account["unsettled_cash_native"] == 200.0
    assert account["unpriced_or_other_native"] == 0.0
    assert native["priced"] == 700.0
    assert native["cash"] == 100.0
    assert native["unsettled_cash"] == 200.0
    assert native["unpriced_or_other"] == 0.0
    assert allocation["unsettled_cash_native"] == 200.0


def _refresh_with_account(tmp_path, monkeypatch, account, *, source_pnl=None):
    profile = TradingProfile(
        id="asistente-casa-live-readonly", connector="asistente-casa", label="Asistente Casa",
        environment="live", transport="local_plugin",
        capabilities=("account.read", "positions.read"), readonly=True,
    )
    resolver = lambda profile_id: profile if profile_id == profile.id else (_ for _ in ()).throw(ValueError(profile_id))
    monkeypatch.setattr(portfolio_service, "profile_by_id", resolver)
    monkeypatch.setattr(trading_connections, "profile_by_id", resolver)
    monkeypatch.setattr(trading_verification, "profile_by_id", resolver)
    monkeypatch.setattr(portfolio_config, "profile_by_id", resolver)
    monkeypatch.setattr(portfolio_config, "list_profiles", lambda: [profile])
    settings = PortfolioSettingsStore(tmp_path / "portfolio.json")
    settings.connection_store.ensure("ars", profile.id, "ARS")
    settings.save({"display_currency": "ARS", "sources": [{
        "connection_id": "ars", "label": "ARS", "enabled": True, "order": 0, "include_cash": True}]})
    def atomic_reader(profile_id, *, connection_id=None):
        assert profile_id == profile.id and connection_id == "ars"
        return {"account": {"account": account}, "positions": {"positions": [{
            "symbol": "GGAL", "quantity": "1", "average_cost": "600", "current_price": "700",
            "market_value": "700", "currency": "ARS", "unrealized_pnl": source_pnl}]}}

    service = PortfolioService(
        PortfolioStore(tmp_path / "portfolio.sqlite3"), settings_store=settings,
        get_account=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("account read must not run")),
        get_positions=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("positions read must not run")),
        get_portfolio_snapshot=atomic_reader,
        get_quote=lambda *a, **k: {},
        fx_fetcher=lambda: (_ for _ in ()).throw(AssertionError("no FX")),
    )
    return service, service.refresh()


def test_cash_semantics_survive_negative_pending_folded_into_cash(tmp_path, monkeypatch):
    # settled 500, pending -200 -> the connector folds economic cash (300) into ``cash``.
    service, snapshot = _refresh_with_account(tmp_path, monkeypatch, {
        "portfolio_value": "1000", "cash": "300", "unsettled_cash": "0", "currency": "ARS",
        "cash_semantics": {
            "settled_cash_ars": 500.0, "unsettled_signed_ars": -200.0, "economic_cash_ars": 300.0,
            "projection": "negative_pending_folded_into_cash", "cash_field_meaning": "economic",
            "secret_extra": "dropped",
        },
    })
    account = snapshot["accounts"][0]
    assert account["cash_native"] == 300.0 and account["unsettled_cash_native"] == 0.0
    assert account["cash_semantics"]["settled_cash_ars"] == 500.0
    assert account["cash_semantics"]["unsettled_signed_ars"] == -200.0
    assert account["cash_semantics"]["economic_cash_ars"] == 300.0
    assert "secret_extra" not in account["cash_semantics"]
    allocation = service.analysis_context()["account_allocation"][0]
    assert allocation["cash_semantics"]["unsettled_signed_ars"] == -200.0


@pytest.mark.parametrize("bad", [
    None,
    {"settled_cash_ars": 1.0},
    {"settled_cash_ars": "x", "unsettled_signed_ars": 0, "economic_cash_ars": 0},
    {"settled_cash_ars": float("nan"), "unsettled_signed_ars": 0, "economic_cash_ars": 0},
])
def test_cash_semantics_absent_or_malformed_is_none(tmp_path, monkeypatch, bad):
    account = {"portfolio_value": "1000", "cash": "300", "unsettled_cash": "0", "currency": "ARS"}
    if bad is not None:
        account["cash_semantics"] = bad
    _, snapshot = _refresh_with_account(tmp_path, monkeypatch, account)
    assert snapshot["accounts"][0]["cash_semantics"] is None


@pytest.mark.parametrize("source_pnl", [123.45, -27.5, 0.0, None])
def test_native_unrealized_pnl_reaches_agent_context_unchanged(tmp_path, monkeypatch, source_pnl):
    service, snapshot = _refresh_with_account(tmp_path, monkeypatch, {
        "portfolio_value": "1000", "cash": "300", "unsettled_cash": "0", "currency": "ARS",
    }, source_pnl=source_pnl)
    assert snapshot["positions"][0]["unrealized_pnl_native"] == source_pnl
    context = service.analysis_context()
    row = context["holdings_native"]["ARS"][0]
    # Price 700 and cost 600 must NOT synthesize +100 when source P&L is null.
    assert row["unrealized_pnl_native"] == source_pnl


def test_native_snapshot_can_be_pinned_across_refreshes_and_rejects_tampering(tmp_path, monkeypatch):
    """The store reconciles native totals itself, since no FX rate can vouch for them."""
    import json
    import sqlite3

    service, first = _refresh_with_account(tmp_path, monkeypatch, {
        "portfolio_value": "1000", "cash": "300", "currency": "ARS",
    })
    second = service.refresh()
    assert service.analysis_context()["snapshot_id"] == second["snapshot_id"]
    pinned = service.analysis_context(snapshot_id=first["snapshot_id"])
    assert pinned["read_identity"]["mode"] == "pinned"
    assert pinned["totals"]["native_by_currency"] == {"ARS": 1000.0}
    assert pinned["holdings_native"]["ARS"][0]["market_value_native"] == 700.0

    path = tmp_path / "portfolio.sqlite3"

    def tamper(edit):
        payload = json.loads(json.dumps(second))
        edit(payload)
        with sqlite3.connect(path) as db:
            db.execute("UPDATE portfolio_snapshots SET payload=? WHERE id=?", (json.dumps(payload), second["snapshot_id"]))
        return service.latest()

    assert tamper(lambda p: None) is not None
    assert tamper(lambda p: p["totals"]["native_by_currency"].update(ARS=1001.0)) is None
    assert tamper(lambda p: p["positions"][0].update(market_value_native=701.0)) is None
    assert tamper(lambda p: p["positions"][0].update(native_currency="USD")) is None
    assert tamper(lambda p: p["accounts"][0].update(cash_native=299.0)) is None
