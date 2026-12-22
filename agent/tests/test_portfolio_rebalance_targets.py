"""Saved allocation targets: validated input for a proposal, shared by every device."""

from __future__ import annotations

import json
import stat

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import tests.test_portfolio_native_rebalance as books
from src.api import portfolio_routes
from src.portfolio.native_book import AllocationError
from src.portfolio.rebalance_targets import RebalanceTargetStore, portfolio_key
from src.portfolio.service import PortfolioService
from src.portfolio.store import PortfolioStore

AAA, BND, FND = "ISIN:XX0000000001", "ISIN:XX0000000002", "SOURCE:broker-a:fund:FND"
URL = "/api/portfolio/rebalance/targets"


def _client(monkeypatch, service):
    monkeypatch.setattr(portfolio_routes, "PortfolioService", lambda **_: service())
    app = FastAPI()
    for guard in (portfolio_routes.require_auth, portfolio_routes.require_settings_write_auth):
        app.dependency_overrides[guard] = lambda: None
    portfolio_routes.register_portfolio_routes(app)
    return TestClient(app)


@pytest.fixture(params=["ARS", "CLP"])
def portfolio(request, tmp_path, monkeypatch):
    harness, snapshot = books._book(tmp_path, monkeypatch, request.param)
    return harness, snapshot, _client(monkeypatch, lambda: harness.service)


def _save(client, snapshot, weights, revision=0):
    return client.put(URL, json={"snapshot_id": snapshot["snapshot_id"], "target_weights": weights, "revision": revision})


def _load(client, **params):
    return client.get(URL, params=params).json()["targets"]


def test_targets_with_cash_survive_a_restart_and_can_be_cleared(portfolio, monkeypatch):
    harness, snapshot, client = portfolio
    assert _load(client) == {"revision": 0, "updated_at": None, "target_weights": {}, "symbols": {}}
    saved = _save(client, snapshot, {AAA: 0.6, BND: 0, FND: 0.15, "CASH": 0.25}).json()["targets"]
    assert saved["revision"] == 1 and saved["target_weights"] == {AAA: 0.6, BND: 0, FND: 0.15, "CASH": 0.25}
    assert saved["symbols"] == {AAA: "AAA", BND: "BND", FND: "FND", "CASH": "CASH"}
    path = harness.service.store.path.with_name("rebalance_targets.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # A new process has nothing but the files.
    restarted = _client(monkeypatch, lambda: PortfolioService(PortfolioStore(harness.service.store.path), settings_store=harness.settings))
    assert _load(restarted, snapshot_id=snapshot["snapshot_id"]) == saved == _load(restarted)
    cleared = restarted.delete(URL, params={"snapshot_id": snapshot["snapshot_id"], "revision": 1}).json()["targets"]
    assert cleared["target_weights"] == {} and cleared["revision"] == 2


def test_a_bought_or_sold_holding_never_changes_the_saved_percentages(portfolio, monkeypatch):
    harness, snapshot, client = portfolio
    saved = _save(client, snapshot, {AAA: 0.5, BND: 0.3, FND: 0, "CASH": 0.2}).json()["targets"]
    monkeypatch.setitem(books.BOOKS, "broker-b", [
        ("AAA", "XX0000000001", None, "stock", "EQUITY", "100"), ("NEW", "XX0000000003", None, "stock", "EQUITY", "300")])
    after = harness.service.refresh()
    held = {row["canonical_id"] for row in harness.service.native_allocation()["holdings"]}
    assert "ISIN:XX0000000003" in held and BND not in held
    assert _load(client) == saved
    refused = _save(client, after, saved["target_weights"], revision=1)
    assert refused.status_code == 400 and _load(client) == saved


def test_each_portfolio_keeps_its_own_targets(tmp_path):
    store = RebalanceTargetStore(tmp_path / "rebalance_targets.json")
    one = portfolio_key({"accounts": [{"source_id": "b", "label": "x"}, {"source_id": "a"}]})
    assert one == portfolio_key({"accounts": [{"source_id": "a", "label": "renamed"}, {"source_id": "b"}]})
    other = portfolio_key({"accounts": [{"source_id": "a"}]})
    store.replace(one, {"CASH": 1.0}, {"CASH": "CASH"}, revision=0)
    assert store.load(other)["revision"] == 0
    store.replace(other, {AAA: 1.0}, {AAA: "AAA"}, revision=0)
    assert store.load(one)["target_weights"] == {"CASH": 1.0}
    for accounts in ([], [{"label": "no id"}]):
        with pytest.raises(AllocationError, match="stable account identity"):
            portfolio_key({"accounts": accounts})


def test_a_holding_without_a_stable_identifier_cannot_have_a_saved_target(portfolio, monkeypatch):
    harness, _, client = portfolio
    monkeypatch.setitem(books.BOOKS, "broker-b", [("AAA", "XX0000000001", None, "stock", "EQUITY", "100"),
                                                 ("LOOSE", None, None, "stock", "EQUITY", "300")])
    snapshot = harness.service.refresh()
    loose = next(row["canonical_id"] for row in harness.service.native_allocation()["holdings"] if row["symbol"] == "LOOSE")
    assert loose.startswith("UNRESOLVED:")
    refused = _save(client, snapshot, {loose: 0.5, "CASH": 0.5})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "allocation_identity")
    assert _save(client, snapshot, {loose: 0, "CASH": 1}).json()["targets"]["target_weights"] == {"CASH": 1.0}


def test_a_converted_portfolio_uses_the_same_storage(tmp_path, monkeypatch):
    snapshot = {"snapshot_id": "usd", "accounts": [{"source_id": "broker"}]}
    service = PortfolioService(PortfolioStore(tmp_path / "portfolio.sqlite3"))
    monkeypatch.setattr(service, "snapshot_by_id", lambda _: snapshot)
    monkeypatch.setattr(service, "rebalance", lambda *_: {"rows": [{"canonical_id": "US:MSFT"}, {"canonical_id": "CASH"}]})
    saved = service.save_rebalance_targets("usd", {"US:MSFT": 0.7, "CASH": 0.3}, revision=0)
    assert service.rebalance_targets("usd") == saved and saved["symbols"]["US:MSFT"] == "US:MSFT"


def test_an_older_device_cannot_replace_newer_targets(portfolio):
    _, snapshot, client = portfolio
    assert _save(client, snapshot, {AAA: 1}).status_code == 200
    stale = _save(client, snapshot, {"CASH": 1})
    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "allocation_changed")
    assert client.delete(URL, params={"snapshot_id": snapshot["snapshot_id"], "revision": 0}).status_code == 409
    assert _load(client)["target_weights"] == {AAA: 1.0}


@pytest.mark.parametrize("weights", [{AAA: 0.5}, {"ISIN:UNKNOWN": 1}, {AAA: 1.5, "CASH": -0.5}, {}])
def test_only_targets_that_give_a_valid_proposal_are_saved(portfolio, weights):
    _, snapshot, client = portfolio
    assert _save(client, snapshot, weights).status_code == 400
    assert _save(client, {"snapshot_id": "missing"}, {"CASH": 1}).json()["detail"]["code"] == "allocation_snapshot"
    assert _load(client)["revision"] == 0


@pytest.mark.parametrize("content", ["{", "[]", '{"portfolios": {"p": {"revision": 1, "target_weights": {"A": 2}, "symbols": {}}}}'])
def test_an_unreadable_file_is_reported_and_kept(tmp_path, content):
    path = tmp_path / "rebalance_targets.json"
    path.write_text(content)
    store = RebalanceTargetStore(path)
    for call in (lambda: store.load("p"), lambda: store.replace("p", {}, {}, revision=0)):
        with pytest.raises(AllocationError) as error:
            call()
        assert error.value.code == "unreadable"
    assert path.read_text() == content


def test_writes_need_the_settings_permission_and_every_code_is_translated():
    app = FastAPI()
    portfolio_routes.register_portfolio_routes(app)
    guards = {(method, dependency.call) for route in app.routes if getattr(route, "path", "") == URL
              for method in route.methods for dependency in route.dependant.dependencies}
    assert ("PUT", portfolio_routes.require_settings_write_auth) in guards
    assert ("DELETE", portfolio_routes.require_settings_write_auth) in guards

    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    source = "".join((root / "agent/src/portfolio" / name).read_text(encoding="utf-8")
                     for name in ("native_book.py", "rebalance.py", "rebalance_targets.py", "service.py"))
    codes = set(re.findall(r'AllocationError\(\s*"(\w+)"', source))
    locales = [path for path in (root / "frontend/src/i18n/locales").glob("*.json") if path.name != "tsconfig.json"]
    assert len(locales) == 11
    for locale in locales:
        assert set(json.loads(locale.read_text(encoding="utf-8"))["portfolio"]["rebalance"]["errors"]) == codes, locale.name
