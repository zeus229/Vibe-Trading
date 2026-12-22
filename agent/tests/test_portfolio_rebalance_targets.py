"""Saved allocation targets: validated input for a proposal, shared by every device."""

from __future__ import annotations

import stat

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import portfolio_routes
from src.portfolio.rebalance_targets import RebalanceTargetStore, TargetsChanged
from tests.test_portfolio_native_rebalance import _book

AAA, BND = "ISIN:XX0000000001", "ISIN:XX0000000002"
URL = "/api/portfolio/rebalance/targets"


@pytest.fixture
def portfolio(tmp_path, monkeypatch):
    harness, snapshot = _book(tmp_path, monkeypatch, "CLP")
    monkeypatch.setattr(portfolio_routes, "PortfolioService", lambda **_: harness.service)
    app = FastAPI()
    for guard in (portfolio_routes.require_auth, portfolio_routes.require_settings_write_auth):
        app.dependency_overrides[guard] = lambda: None
    portfolio_routes.register_portfolio_routes(app)
    return harness, snapshot, TestClient(app)


def test_targets_survive_a_new_store_and_can_be_cleared(portfolio):
    harness, snapshot, client = portfolio
    assert client.get(URL).json()["targets"] == {"revision": 0, "updated_at": None, "target_weights": {}, "symbols": {}}
    body = {"snapshot_id": snapshot["snapshot_id"], "target_weights": {AAA: 0.6, BND: 0, "CASH": 0.4}, "revision": 0}
    saved = client.put(URL, json=body).json()["targets"]
    assert saved["revision"] == 1 and saved["target_weights"] == {AAA: 0.6, "CASH": 0.4}
    assert saved["symbols"] == {AAA: "AAA", "CASH": "CASH"}
    path = harness.service.store.path.with_name("rebalance_targets.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert RebalanceTargetStore(path).load() == saved == client.get(URL).json()["targets"]

    harness.service.refresh()
    assert client.get(URL).json()["targets"] == saved
    cleared = client.delete(URL, params={"revision": 1}).json()["targets"]
    assert cleared["target_weights"] == {} and cleared["revision"] == 2


def test_an_older_device_cannot_replace_newer_targets(portfolio):
    _, snapshot, client = portfolio
    body = {"snapshot_id": snapshot["snapshot_id"], "target_weights": {AAA: 1}, "revision": 0}
    assert client.put(URL, json=body).status_code == 200
    assert client.put(URL, json={**body, "target_weights": {"CASH": 1}}).status_code == 409
    assert client.delete(URL, params={"revision": 0}).status_code == 409
    assert client.get(URL).json()["targets"]["target_weights"] == {AAA: 1.0}


@pytest.mark.parametrize("weights", [{AAA: 0.5}, {"ISIN:UNKNOWN": 1}, {AAA: 1.5, "CASH": -0.5}, {}])
def test_only_targets_that_give_a_valid_proposal_are_saved(portfolio, weights):
    _, snapshot, client = portfolio
    body = {"snapshot_id": snapshot["snapshot_id"], "target_weights": weights, "revision": 0}
    assert client.put(URL, json=body).status_code == 400
    assert client.put(URL, json={**body, "snapshot_id": "missing", "target_weights": {"CASH": 1}}).status_code == 400
    assert client.get(URL).json()["targets"]["revision"] == 0


@pytest.mark.parametrize("content", ["{", "[]", '{"revision": 1, "target_weights": {"A": 2}, "symbols": {}}'])
def test_an_unreadable_file_is_reported_and_kept(tmp_path, content):
    path = tmp_path / "rebalance_targets.json"
    path.write_text(content)
    store = RebalanceTargetStore(path)
    with pytest.raises(ValueError, match="unreadable"):
        store.load()
    with pytest.raises(ValueError, match="unreadable"):
        store.replace({}, {}, revision=0)
    assert path.read_text() == content


def test_writes_need_the_settings_permission():
    app = FastAPI()
    portfolio_routes.register_portfolio_routes(app)
    guards = {(method, dependency.call) for route in app.routes if getattr(route, "path", "") == URL
              for method in route.methods for dependency in route.dependant.dependencies}
    assert ("PUT", portfolio_routes.require_settings_write_auth) in guards
    assert ("DELETE", portfolio_routes.require_settings_write_auth) in guards
    assert issubclass(TargetsChanged, ValueError)
