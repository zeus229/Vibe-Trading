"""History of sources valued in their own currency, without inventing an exchange rate."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import pytest

from src.portfolio import compatibility
from src.portfolio import config as portfolio_config
from src.portfolio import service as portfolio_service
from src.portfolio.config import PortfolioSettingsStore
from src.portfolio.service import PortfolioService
from src.portfolio.store import PortfolioStore
from src.trading import connections as trading_connections
from src.trading import verification as trading_verification
from src.trading.types import TradingProfile

RATES = (Decimal("7.2"), Decimal("7.8"), "2026-08-09T00:00:00+00:00")


def _profile(name):
    return TradingProfile(
        id=f"{name}-live-readonly", connector=name, label=name, environment="live",
        transport="local_plugin", capabilities=("account.read", "positions.read"), readonly=True,
    )


class Harness:
    """A portfolio whose sources and balances each test controls."""

    def __init__(self, tmp_path, monkeypatch, sources, *, display, fx=None):
        # ``sources`` maps a connector to its currency. Only non-USD ones are native.
        self.currency = dict(sources)
        self.total = {name: "1000" for name in sources}
        self.failing = set()
        profiles = {f"{name}-live-readonly": _profile(name) for name in sources}
        for name, currency in sources.items():
            if currency != "USD":
                monkeypatch.setitem(compatibility.NATIVE_CURRENCY_CONNECTORS, name, currency)

        def resolve(profile_id):
            if profile_id not in profiles:
                raise ValueError(profile_id)
            return profiles[profile_id]

        for module in (portfolio_service, trading_connections, trading_verification, portfolio_config):
            monkeypatch.setattr(module, "profile_by_id", resolve)
        monkeypatch.setattr(portfolio_config, "list_profiles", lambda: list(profiles.values()))
        self.settings = PortfolioSettingsStore(tmp_path / "portfolio.json")
        for name in sources:
            self.settings.connection_store.ensure(name, f"{name}-live-readonly", name)
        self.settings.save({"display_currency": display, "sources": [
            {"connection_id": name, "label": name, "enabled": True, "order": i, "include_cash": True}
            for i, name in enumerate(sources)]})
        self.service = PortfolioService(
            PortfolioStore(tmp_path / "portfolio.sqlite3"), settings_store=self.settings,
            get_account=self._account, get_positions=self._positions, get_quote=lambda *a, **k: {},
            fx_fetcher=fx or (lambda: pytest.fail("a native portfolio must not request FX")),
        )

    def _account(self, profile_id, **_):
        name = profile_id.removesuffix("-live-readonly")
        if name in self.failing:
            raise RuntimeError("source offline")
        return {"account": {"portfolio_value": self.total[name], "cash": "300", "currency": self.currency[name]}}

    def _positions(self, profile_id, **_):
        name = profile_id.removesuffix("-live-readonly")
        value = str(Decimal(self.total[name]) - 300)
        return {"positions": [{"symbol": "ABC", "quantity": "1", "current_price": value,
                               "market_value": value, "currency": self.currency[name], "asset_type": "stock"}]}

    def add_legacy(self, snapshot, created_at, identifier="legacy", **account):
        """Store a capture from before accounts recorded their identity."""
        legacy = deepcopy(snapshot)
        legacy.update(snapshot_id=identifier, created_at=created_at)
        for row in legacy["accounts"]:
            for key in ("binding_key", "observed_account_key", "read_origin", "environment", "include_cash"):
                row.pop(key, None)
            row.update(account)
        self.service.store.save_snapshot(legacy)
        return legacy


@pytest.mark.parametrize("currency", ["ARS", "CLP"])
def test_native_history_uses_the_source_currency_and_never_a_zero_usd_total(tmp_path, monkeypatch, currency):
    book = Harness(tmp_path, monkeypatch, {"native-demo": currency}, display=currency)
    book.service.refresh()
    book.total["native-demo"] = "1250.5"
    book.service.refresh()

    rows = book.service.history()

    assert [row["native_totals"] for row in rows] == [{currency: "1000.0"}, {currency: "1250.5"}]
    for row in rows:
        assert row["mixed_valuation"] is False and "recovered" not in row
        assert row["total_usd"] is row["total_cny"] is row["total_hkd"] is row["total_eur"] is None
        assert row["converted_totals"] == {}


def test_converted_history_keeps_its_contract(tmp_path, monkeypatch):
    book = Harness(tmp_path, monkeypatch, {"usd-demo": "USD"}, display="USD", fx=lambda: RATES)
    book.service.refresh()

    row, = book.service.history()

    assert [Decimal(row[key]) for key in ("total_usd", "total_cny", "total_hkd")] == [1000, 7200, 7800]
    assert not {"native_totals", "mixed_valuation", "recovered"} & row.keys()


def test_mixed_units_have_no_single_total(tmp_path, monkeypatch):
    book = Harness(tmp_path, monkeypatch, {"native-demo": "ARS", "usd-demo": "USD"}, display="ARS", fx=lambda: RATES)
    snapshot = book.service.refresh()
    assert snapshot["totals"]["usd"] == 1000.0 and snapshot["totals"]["display"] is None

    row, = book.service.history()

    assert row["mixed_valuation"] is True and row["native_totals"] == {"ARS": "1000.0"}
    # USD 1000 covers one of two accounts, so it is not offered as the portfolio total.
    assert row["total_usd"] is row["total_cny"] is None and row["converted_totals"] == {}


def test_partial_native_snapshots_stay_out_of_the_series(tmp_path, monkeypatch):
    book = Harness(tmp_path, monkeypatch, {"native-demo": "ARS"}, display="ARS")
    book.service.refresh()
    book.failing.add("native-demo")
    assert book.service.refresh()["complete"] is False
    book.failing.clear()
    book.service.refresh()
    assert len(book.service.history()) == 2


@pytest.mark.parametrize("edit", [
    lambda p: p["totals"]["native_by_currency"].update(ARS=2000.0),
    lambda p: p["positions"][0].update(market_value_native=701.0),
    lambda p: p["positions"][0].update(native_currency="CLP"),
])
def test_unreconciled_native_totals_are_excluded(tmp_path, monkeypatch, edit):
    book = Harness(tmp_path, monkeypatch, {"native-demo": "ARS"}, display="ARS")
    snapshot = deepcopy(book.service.refresh())
    snapshot.update(snapshot_id="edited", created_at="2099-01-01T00:00:00+00:00")
    edit(snapshot)
    book.service.store.save_snapshot(snapshot)
    assert "edited" not in [row["id"] for row in book.service.history()]


def _recoverable(tmp_path, monkeypatch, **account):
    """Leave one unbound capture followed by a bound one."""
    book = Harness(tmp_path, monkeypatch, {"native-demo": "ARS"}, display="ARS")
    saved = []
    with monkeypatch.context() as patch:
        patch.setattr(book.service.store, "save_snapshot", lambda payload, **_: saved.append(payload))
        book.service.refresh()
    legacy = book.add_legacy(saved[0], "2098-01-01T00:00:00+00:00", **account)
    newest = {**saved[0], "snapshot_id": "newest", "created_at": "2099-01-01T00:00:00+00:00"}
    book.service.store.save_snapshot(newest)
    return book, legacy


def test_owner_verified_native_snapshots_join_the_current_series(tmp_path, monkeypatch):
    book, legacy = _recoverable(tmp_path, monkeypatch)
    service = book.service
    assert "legacy" not in [row["id"] for row in service.history()]
    assert service.recover_legacy("legacy", lambda *_: False) is False
    assert "legacy" not in [row["id"] for row in service.history()]

    assert service.recover_legacy("legacy", lambda *_: True)

    rows = {row["id"]: row for row in service.history()}
    assert rows["legacy"]["recovered"] is True and rows["legacy"]["native_totals"] == {"ARS": "1000.0"}
    assert "recovered" not in rows["newest"]
    assert service.store.get("legacy") == legacy

    # A replaced connection revokes the verification along with the current rows.
    registry = service.settings_store.connection_store
    registry.path.unlink()
    registry.ensure("native-demo", "native-demo-live-readonly", "native-demo")
    assert service.history() == []


def test_recovery_never_joins_a_contradicting_identity(tmp_path, monkeypatch):
    book, _ = _recoverable(tmp_path, monkeypatch, environment="paper")
    assert book.service.recover_legacy("legacy", lambda *_: True)
    assert [row["id"] for row in book.service.history()] == ["newest"]


def test_recovery_never_joins_sources_that_need_login_evidence(tmp_path, monkeypatch):
    from src.portfolio import store

    book, _ = _recoverable(tmp_path, monkeypatch)
    assert book.service.recover_legacy("legacy", lambda *_: True)
    monkeypatch.setattr(store, "requires_login_evidence", lambda row: True)
    assert "legacy" not in [row["id"] for row in book.service.history()]


def test_older_valuation_versions_are_not_recoverable(tmp_path, monkeypatch):
    book, _ = _recoverable(tmp_path, monkeypatch)
    old = book.service.store.get("legacy")
    old.update(snapshot_id="v3", created_at="2098-06-01T00:00:00+00:00", valuation_version=3)
    book.service.store.save_snapshot(old)
    assert "v3" not in [key for key, _ in book.service.recovery_candidates()]
    with pytest.raises(ValueError):
        book.service.recover_legacy("v3", lambda *_: True)
