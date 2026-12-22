"""Connector-supplied daily valuations: contract, capability and portfolio read."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from src.portfolio.config import PortfolioSettingsStore
from src.portfolio.external_history import checked_history
from src.portfolio.service import PortfolioService
from src.portfolio.store import PortfolioStore
from src.trading import service as trading_service
from src.trading.connections import ConnectionStore
from src.trading.local_plugins import parse_manifest

SERIES = {
    "contract": "portfolio_history.v1",
    "native_currency": "CLP",
    "measure": "end_of_day_net_assets",
    "includes_cash": True,
    "includes_external_flows": True,
    "currencies": {"CLP": {"role": "native"}, "USD": {"role": "converted", "method": "Source daily rate"}},
    "points": [
        {"date": "2026-03-02", "values": {"CLP": 1000.0, "USD": 1.1}, "basis": "estimated", "quality": "rebuilt"},
        {"date": "2026-03-04", "values": {"CLP": 1010.0}, "basis": "observed", "quality": "broker_close"},
    ],
    "gaps": ["2026-03-03"],
}

_ADAPTER = """\
import json, os

def check_status(*, credentials, config):
    return {"status": "ok", "readonly": True}

def get_account_snapshot(*, credentials, config):
    return {"account": {}}

def get_positions(*, credentials, config):
    return {"positions": []}
"""
_HISTORY = """
def get_portfolio_history(*, credentials, config, start=None, end=None):
    if os.environ.get("FAKE_HISTORY_FAIL"):
        raise RuntimeError("secret detail http://internal")
    return json.loads(os.environ["FAKE_HISTORY"])
"""


def _manifest(capabilities):
    return {
        "schema_version": 1,
        "profile": {"id": "fake-live-readonly", "connector": "fake", "label": "Fake", "environment": "live",
                    "readonly": True, "capabilities": capabilities},
        "entrypoint": "adapter.py",
        "auth": {"type": "environment", "fields": []},
    }


class _NoSecrets:
    def get_password(self, *_):
        return None

    def set_password(self, *_):
        return None

    def delete_password(self, *_):
        return None


@pytest.fixture()
def plugin(tmp_path: Path, monkeypatch):
    root = tmp_path / "runtime"
    folder = root / "connectors" / "fake"
    folder.mkdir(parents=True)
    monkeypatch.setattr("src.trading.credentials.CredentialStore.backend", property(lambda self: _NoSecrets()))
    monkeypatch.setattr("src.trading.connections.get_runtime_root", lambda: root)
    monkeypatch.setattr("src.trading.local_plugins.get_runtime_root", lambda: root)
    monkeypatch.setenv("FAKE_HISTORY", json.dumps(SERIES))

    def install(capabilities, *, history=True):
        (folder / "connector.json").write_text(json.dumps(_manifest(capabilities)))
        (folder / "adapter.py").write_text(_ADAPTER + (_HISTORY if history else ""))
        settings = PortfolioSettingsStore(root / "portfolio.json")
        if not any(row.id == "fake" for row in settings.connection_store.list()):
            ConnectionStore().create("fake", "fake-live-readonly", "Fake")
        settings.save({"display_currency": "USD", "sources": [
            {"connection_id": "fake", "label": "Fake", "enabled": True, "order": 0, "include_cash": True}]})
        return PortfolioService(PortfolioStore(tmp_path / "portfolio.sqlite3"), settings_store=settings,
                                get_account=lambda *a, **k: {}, get_positions=lambda *a, **k: {},
                                get_quote=lambda *a, **k: {}, fx_fetcher=lambda: pytest.fail("no FX"))
    return install


def test_a_declared_history_is_read_checked_and_kept_separate(plugin):
    service = plugin(["account.read", "positions.read", "portfolio_history.read"])
    [series] = service.external_history()
    assert series["status"] == "ok" and series["source_id"] == "fake" and series["native_currency"] == "CLP"
    assert [p["date"] for p in series["points"]] == ["2026-03-02", "2026-03-04"]
    assert series["gaps"] == ["2026-03-03"]
    assert series["currencies"]["USD"] == {"role": "converted", "method": "Source daily rate"}
    assert service.history(100) == []


def test_sources_without_the_capability_are_not_called(plugin):
    service = plugin(["account.read", "positions.read"])
    assert service.external_history() == []
    assert trading_service.get_portfolio_history("fake-live-readonly", connection_id="fake")["status"] == "error"


def test_a_declared_capability_without_the_operation_reports_unsupported(plugin):
    service = plugin(["account.read", "positions.read", "portfolio_history.read"], history=False)
    [series] = service.external_history()
    assert series["status"] == "error" and "contract" in series["error"]


def test_unexpected_connector_failures_do_not_leak_details(plugin, monkeypatch):
    service = plugin(["account.read", "positions.read", "portfolio_history.read"])
    monkeypatch.setenv("FAKE_HISTORY_FAIL", "1")
    [series] = service.external_history()
    assert series == {"source_id": "fake", "label": "Fake", "profile_id": "fake-live-readonly",
                      "status": "error", "error": "Portfolio history unavailable."}


@pytest.mark.parametrize("extra", ["portfolio_history.write", "orders.place"])
def test_manifests_still_reject_other_capabilities(tmp_path, extra):
    path = tmp_path / "connector.json"
    (tmp_path / "adapter.py").write_text(_ADAPTER)
    path.write_text(json.dumps(_manifest(["account.read", "positions.read", extra])))
    with pytest.raises(ValueError, match="read capabilities only"):
        parse_manifest(path)
    path.write_text(json.dumps(_manifest(["account.read", "positions.read", "portfolio_history.read"])))
    assert "portfolio_history.read" in parse_manifest(path).profile.capabilities


def _bad(**changes):
    payload = deepcopy(SERIES)
    payload.update(changes)
    return payload


@pytest.mark.parametrize("payload", [
    _bad(contract="portfolio_history.v2"),
    _bad(native_currency="XXX1"),
    _bad(currencies={"CLP": {"role": "native"}, "USD": {"role": "native"}}),
    _bad(currencies={"CLP": {"role": "native"}, "USD": {"role": "converted"}}),
    _bad(currencies={"USD": {"role": "converted", "method": "x"}}),
    _bad(points=list(reversed(SERIES["points"]))),
    _bad(points=[dict(SERIES["points"][0], basis="interpolated")]),
    _bad(points=[dict(SERIES["points"][0], values={"USD": 1.0})]),
    _bad(points=[dict(SERIES["points"][0], values={"CLP": 1.0, "EUR": 1.0})]),
    _bad(points=[dict(SERIES["points"][0], values={"CLP": float("nan")})]),
    _bad(points=[dict(SERIES["points"][0], values={"CLP": -1.0})]),
    _bad(points=[dict(SERIES["points"][0], values={"CLP": True})]),
    _bad(gaps=["2026-03-09"]),
])
def test_series_outside_the_contract_are_rejected(payload):
    with pytest.raises(ValueError):
        checked_history(payload)


def test_unknown_fields_are_dropped():
    payload = _bad(account_number="123", points=[dict(SERIES["points"][0], note="x")], gaps=[])
    checked = checked_history(payload)
    assert "account_number" not in checked and "note" not in checked["points"][0]
